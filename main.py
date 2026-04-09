from __future__ import annotations

import csv
from dataclasses import dataclass
from html import escape
import json
import os
from pathlib import Path
import re
import sys

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover
    OpenAI = None


META_MARKER = "__meta__"
DEFAULT_GPT_MODEL = "gpt-5.4-mini"
GPT_MODELS = ["gpt-5.4-mini", "gpt-5.4", "gpt-5.4-nano"]
PIN_FUNCTION_ROLE = Qt.UserRole
COMPONENT_VALUE_ROLE = Qt.UserRole + 1
ALL_FILTER = "Wszystkie"
GPT_ISSUES_FILTER = "Tylko GPT NIE/NIEPEWNE"

TABLE_HEADERS = [
    "Podzespół",
    "PIN",
    "NET",
    "Sprawdzone na schemacie",
    "Sprawdzone na PCB",
    "GPT Approved",
    "GPT Uwagi",
]
CSV_HEADERS = TABLE_HEADERS + ["Funkcja pinu", "Wartość podzespołu"]
CHECKBOX_COLUMNS = [3, 4]


@dataclass
class CommissionRow:
    component: str = ""
    pin: str = ""
    net: str = ""
    schematic_ok: bool = False
    pcb_ok: bool = False
    gpt_approved: str = ""
    gpt_notes: str = ""
    pin_function: str = ""
    component_value: str = ""

    def as_csv_row(self) -> list[str]:
        return [
            self.component,
            self.pin,
            self.net,
            str(self.schematic_ok),
            str(self.pcb_ok),
            self.gpt_approved,
            self.gpt_notes,
            self.pin_function,
            self.component_value,
        ]

    @classmethod
    def from_csv_row(cls, row: list[str]) -> "CommissionRow":
        padded = (row + ["", "", "", "False", "False", "", "", "", ""])[:9]
        return cls(
            component=padded[0],
            pin=padded[1],
            net=padded[2],
            schematic_ok=padded[3].strip().lower() == "true",
            pcb_ok=padded[4].strip().lower() == "true",
            gpt_approved=padded[5],
            gpt_notes=padded[6],
            pin_function=padded[7],
            component_value=padded[8],
        )


def count_parentheses_outside_strings(text: str) -> int:
    depth_change = 0
    in_string = False
    escape = False

    for char in text:
        if escape:
            escape = False
            continue
        if char == "\\" and in_string:
            escape = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "(":
            depth_change += 1
        elif char == ")":
            depth_change -= 1

    return depth_change


def decode_kicad_text(text: str) -> str:
    replacements = {
        "{slash}": "/",
        "{dblquote}": '"',
        "{lt}": "<",
        "{gt}": ">",
        "{backslash}": "\\",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)
    return text


def find_kicad_project_in_directory(directory: Path) -> Path:
    project_files = sorted(directory.glob("*.kicad_pro"))
    if project_files:
        return project_files[0]

    pcb_files = sorted(directory.glob("*.kicad_pcb"))
    if pcb_files:
        return pcb_files[0]

    recursive_projects = sorted(directory.rglob("*.kicad_pro"))
    if recursive_projects:
        return recursive_projects[0]

    recursive_pcbs = sorted(directory.rglob("*.kicad_pcb"))
    if recursive_pcbs:
        return recursive_pcbs[0]

    raise ValueError(f"Nie znaleziono projektu KiCad w folderze:\n{directory}")


def resolve_kicad_path(kicad_path: str) -> Path:
    path = Path(kicad_path).expanduser()
    if path.is_dir():
        return find_kicad_project_in_directory(path)
    return path


def resolve_pcb_path(kicad_path: str) -> Path:
    path = resolve_kicad_path(kicad_path)
    if path.suffix == ".kicad_pcb":
        return path
    if path.suffix == ".kicad_pro":
        return path.with_suffix(".kicad_pcb")
    raise ValueError("Wskaż plik `.kicad_pro`, `.kicad_pcb` albo folder projektu KiCad.")


def _pin_sort_key(pin: str) -> tuple[int, str]:
    return (0, f"{int(pin):08d}") if pin.isdigit() else (1, pin)


def _component_sort_key(component: str) -> tuple[str, int | str]:
    match = re.match(r"([A-Za-z#]+)(\d+)$", component)
    if match:
        return (match.group(1), int(match.group(2)))
    return (component, component)


def _net_sort_key(net: str) -> tuple[int, int | str, str]:
    if net.startswith("/"):
        return (0, net.count("/"), net)
    return (1, net, net)


def _extract_blocks(block_text: str, start_prefix: str) -> list[str]:
    blocks: list[str] = []
    current_block: list[str] = []
    collecting = False
    depth = 0

    for line in block_text.splitlines(keepends=True):
        stripped = line.lstrip()
        if not collecting and stripped.startswith(start_prefix):
            collecting = True
            current_block = [line]
            depth = count_parentheses_outside_strings(line)
            if depth == 0:
                blocks.append("".join(current_block))
                current_block = []
                collecting = False
            continue

        if not collecting:
            continue

        current_block.append(line)
        depth += count_parentheses_outside_strings(line)
        if depth == 0:
            blocks.append("".join(current_block))
            current_block = []
            collecting = False

    return blocks


def parse_pcb_commission_rows(pcb_path: Path) -> list[CommissionRow]:
    footprint_blocks = _extract_blocks(pcb_path.read_text(encoding="utf-8"), "(footprint ")
    rows: list[CommissionRow] = []

    ref_pattern = re.compile(r'\(property "Reference" "([^"]+)"')
    value_pattern = re.compile(r'\(property "Value" "([^"]+)"')
    pad_pattern = re.compile(r'\(pad "([^"]+)"')
    net_pattern = re.compile(r'\(net \d+ "([^"]*)"')
    pinfunction_pattern = re.compile(r'\(pinfunction "([^"]*)"')

    for footprint_block in footprint_blocks:
        reference_match = ref_pattern.search(footprint_block)
        if not reference_match:
            continue

        reference = decode_kicad_text(reference_match.group(1).strip())
        value_match = value_pattern.search(footprint_block)
        component_value = decode_kicad_text(value_match.group(1).strip()) if value_match else ""

        for pad_block in _extract_blocks(footprint_block, "(pad "):
            pad_match = pad_pattern.search(pad_block)
            net_match = net_pattern.search(pad_block)
            if not pad_match or not net_match:
                continue

            pinfunction_match = pinfunction_pattern.search(pad_block)
            pin_function = decode_kicad_text(pinfunction_match.group(1).strip()) if pinfunction_match else ""

            rows.append(
                CommissionRow(
                    component=reference,
                    pin=decode_kicad_text(pad_match.group(1).strip()),
                    net=decode_kicad_text(net_match.group(1).strip()),
                    pin_function=pin_function,
                    component_value=component_value,
                )
            )

    rows.sort(key=lambda row: (_component_sort_key(row.component), _pin_sort_key(row.pin), row.net))
    return rows


def parse_gpt_json(text: str) -> tuple[str, str]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return "BŁĄD", text.strip()
        payload = json.loads(match.group(0))

    approved = str(payload.get("approved", "")).strip().upper()
    notes = str(payload.get("notes", "")).strip()

    mapping = {
        "YES": "TAK",
        "NO": "NIE",
        "UNCERTAIN": "NIEPEWNE",
        "TAK": "TAK",
        "NIE": "NIE",
        "NIEPEWNE": "NIEPEWNE",
    }
    return mapping.get(approved, approved or "NIEPEWNE"), notes


def build_gpt_prompt(row: CommissionRow) -> str:
    return f"""
Jesteś inżynierem elektroniki robiącym szybki sanity-check połączenia PCB.

Oceń tylko na podstawie danych wejściowych, czy połączenie wygląda sensownie.
Nie zakładaj rzeczy, których nie widać. Jeśli nie jesteś pewny, zwróć UNCERTAIN.

Zwróć WYŁĄCZNIE JSON w formacie:
{{"approved":"YES|NO|UNCERTAIN","notes":"krótka uwaga po polsku"}}

Dane:
- podzespół: {row.component}
- wartość / typ układu: {row.component_value or "brak"}
- pin: {row.pin}
- funkcja pinu: {row.pin_function or "brak"}
- net: {row.net}

Zasady:
- YES tylko jeśli nazwa netu i funkcja pinu do siebie pasują lub brak czerwonej flagi.
- NO jeśli połączenie wygląda podejrzanie lub sprzecznie.
- UNCERTAIN jeśli danych jest za mało.
- notes ma być krótkie i konkretne.
""".strip()


def build_gpt_component_prompt(component: str, rows: list[CommissionRow]) -> str:
    lines = []
    for row in rows:
        lines.append(
            f"- pin {row.pin} | funkcja: {row.pin_function or 'brak'} | net: {row.net}"
        )

    pins_text = "\n".join(lines)
    component_value = rows[0].component_value if rows else ""
    return f"""
Jesteś inżynierem elektroniki robiącym przegląd całego podzespołu na PCB.

Sprawdź całościowo sensowność połączeń dla jednego układu.
Jeśli nie masz pewności, oznacz wynik jako UNCERTAIN.

Zwróć WYŁĄCZNIE JSON w formacie:
{{"approved":"YES|NO|UNCERTAIN","notes":"krótkie uwagi po polsku dla całego podzespołu"}}

Podzespół: {component}
Typ / wartość: {component_value or "brak"}

Piny:
{pins_text}
""".strip()


def should_show_row(row: CommissionRow, filter_value: str) -> bool:
    if filter_value == GPT_ISSUES_FILTER:
        return row.gpt_approved in {"NIE", "NIEPEWNE", "BŁĄD"}
    return True


def rows_to_html(rows: list[CommissionRow], title: str) -> str:
    body_rows = []
    for row in rows:
        body_rows.append(
            "<tr>"
            f"<td>{escape(row.component)}</td>"
            f"<td>{escape(row.pin)}</td>"
            f"<td>{escape(row.net)}</td>"
            f"<td>{escape(row.pin_function)}</td>"
            f"<td>{escape(row.component_value)}</td>"
            f"<td>{escape(row.gpt_approved)}</td>"
            f"<td>{escape(row.gpt_notes)}</td>"
            "</tr>"
        )

    table_rows = "\n".join(body_rows)
    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="utf-8">
  <title>{escape(title)}</title>
  <style>
    body {{
      font-family: Arial, sans-serif;
      margin: 24px;
      background: #f5f5f5;
      color: #222;
    }}
    h1 {{
      margin-bottom: 16px;
    }}
    table {{
      border-collapse: collapse;
      width: 100%;
      background: white;
    }}
    th, td {{
      border: 1px solid #ccc;
      padding: 8px;
      text-align: left;
      vertical-align: top;
    }}
    th {{
      background: #e9ecef;
    }}
    tr:nth-child(even) {{
      background: #f8f9fa;
    }}
  </style>
</head>
<body>
  <h1>{escape(title)}</h1>
  <table>
    <thead>
      <tr>
        <th>Podzespół</th>
        <th>PIN</th>
        <th>NET</th>
        <th>Funkcja pinu</th>
        <th>Wartość podzespołu</th>
        <th>GPT Approved</th>
        <th>GPT Uwagi</th>
      </tr>
    </thead>
    <tbody>
      {table_rows}
    </tbody>
  </table>
</body>
</html>
"""


def gpt_status_colors(status: str) -> tuple[QColor, QColor]:
    normalized = status.strip().upper()
    if normalized == "TAK":
        return QColor("#e8f5e9"), QColor("#1b5e20")
    if normalized == "NIE":
        return QColor("#ffebee"), QColor("#b71c1c")
    if normalized in {"NIEPEWNE", "BŁĄD"}:
        return QColor("#fff8e1"), QColor("#8d6e00")
    return QColor("#ffffff"), QColor("#222222")


class CommissioningWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PCB Commissioner")
        self.resize(1500, 800)

        self.settings = QSettings("PCBCommissioner", "PCBCommissioner")
        self.status_label = QLabel("Gotowe do pracy.")
        self.csv_path_input = QLineEdit()
        self.kicad_path_input = QLineEdit()
        self.api_key_input = QLineEdit()
        self.toggle_api_visibility_button = QPushButton("Pokaż klucz")
        self.clear_api_key_button = QPushButton("Wyczyść klucz")
        self.model_combo = QComboBox()
        self.model_combo.addItems(GPT_MODELS)
        self.filter_combo = QComboBox()
        self.filter_combo.addItems([ALL_FILTER, GPT_ISSUES_FILTER])
        self.table = QTableWidget(0, len(TABLE_HEADERS))
        self._building_table = False
        self.all_rows: list[CommissionRow] = []

        self._build_ui()
        self._restore_settings()

        if not self.all_rows:
            self.all_rows = [CommissionRow()]
            self._refresh_table()

    def _build_ui(self) -> None:
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        csv_row = QHBoxLayout()
        csv_row.addWidget(QLabel("CSV:"))
        csv_row.addWidget(self.csv_path_input)

        pick_csv_button = QPushButton("Wybierz CSV")
        pick_csv_button.clicked.connect(self.pick_csv_path)
        csv_row.addWidget(pick_csv_button)

        load_csv_button = QPushButton("Wczytaj CSV")
        load_csv_button.clicked.connect(self.load_csv)
        csv_row.addWidget(load_csv_button)
        layout.addLayout(csv_row)

        kicad_row = QHBoxLayout()
        kicad_row.addWidget(QLabel("Projekt KiCad lub folder:"))
        kicad_row.addWidget(self.kicad_path_input)

        pick_kicad_button = QPushButton("Wybierz folder")
        pick_kicad_button.clicked.connect(self.pick_kicad_path)
        kicad_row.addWidget(pick_kicad_button)

        import_button = QPushButton("Zaciągnij z KiCad")
        import_button.clicked.connect(self.load_from_kicad)
        kicad_row.addWidget(import_button)

        save_button = QPushButton("Zapisz CSV")
        save_button.clicked.connect(self.save_csv)
        kicad_row.addWidget(save_button)
        layout.addLayout(kicad_row)

        gpt_row = QHBoxLayout()
        gpt_row.addWidget(QLabel("OpenAI API key:"))
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.api_key_input.setPlaceholderText("sk-...")
        gpt_row.addWidget(self.api_key_input)

        self.toggle_api_visibility_button.clicked.connect(self.toggle_api_key_visibility)
        gpt_row.addWidget(self.toggle_api_visibility_button)

        self.clear_api_key_button.clicked.connect(self.clear_api_key)
        gpt_row.addWidget(self.clear_api_key_button)

        gpt_row.addWidget(QLabel("Model:"))
        gpt_row.addWidget(self.model_combo)

        test_connection_button = QPushButton("Test OpenAI")
        test_connection_button.clicked.connect(self.test_openai_connection)
        gpt_row.addWidget(test_connection_button)
        layout.addLayout(gpt_row)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filtr widoku:"))
        self.filter_combo.currentTextChanged.connect(self._refresh_table)
        filter_row.addWidget(self.filter_combo)
        filter_row.addStretch(1)
        layout.addLayout(filter_row)

        self.table.setHorizontalHeaderLabels(TABLE_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.itemChanged.connect(self.on_item_changed)
        layout.addWidget(self.table)

        buttons_row = QHBoxLayout()

        add_button = QPushButton("Dodaj wiersz")
        add_button.clicked.connect(self.add_row)
        buttons_row.addWidget(add_button)

        remove_button = QPushButton("Usuń zaznaczony")
        remove_button.clicked.connect(self.remove_selected_row)
        buttons_row.addWidget(remove_button)

        clear_button = QPushButton("Wyczyść tabelę")
        clear_button.clicked.connect(self.clear_table)
        buttons_row.addWidget(clear_button)

        sort_component_button = QPushButton("Sortuj po podzespole")
        sort_component_button.clicked.connect(self.sort_by_component)
        buttons_row.addWidget(sort_component_button)

        sort_net_button = QPushButton("Sortuj po necie")
        sort_net_button.clicked.connect(self.sort_by_net)
        buttons_row.addWidget(sort_net_button)

        gpt_component_button = QPushButton("Sprawdź podzespół")
        gpt_component_button.clicked.connect(self.analyze_selected_component_with_gpt)
        buttons_row.addWidget(gpt_component_button)

        gpt_all_button = QPushButton("Sprawdź całość")
        gpt_all_button.clicked.connect(self.analyze_components_with_gpt)
        buttons_row.addWidget(gpt_all_button)

        export_csv_button = QPushButton("Eksport raportu CSV")
        export_csv_button.clicked.connect(self.export_gpt_report_csv)
        buttons_row.addWidget(export_csv_button)

        export_html_button = QPushButton("Eksport raportu HTML")
        export_html_button.clicked.connect(self.export_gpt_report_html)
        buttons_row.addWidget(export_html_button)

        buttons_row.addStretch(1)
        layout.addLayout(buttons_row)

        info_label = QLabel(
            "Klucz API możesz wpisać w apce. Jeśli ustawisz OPENAI_API_KEY w systemie, on ma priorytet nad polem w GUI."
        )
        layout.addWidget(info_label)
        layout.addWidget(self.status_label)
        self.setCentralWidget(central)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)

    def _persist_settings(self) -> None:
        self.settings.setValue("paths/csv", self.csv_path_input.text().strip())
        self.settings.setValue("paths/kicad", self.kicad_path_input.text().strip())
        self.settings.setValue("filters/view", self.filter_combo.currentText())
        self.settings.setValue("openai/api_key", self.api_key_input.text().strip())
        self.settings.setValue("openai/model", self.model_combo.currentText())
        self.settings.setValue("openai/show_key", self.api_key_input.echoMode() == QLineEdit.Normal)

    def _restore_settings(self) -> None:
        self.csv_path_input.setText(self.settings.value("paths/csv", "", str))
        self.kicad_path_input.setText(self.settings.value("paths/kicad", "", str))
        self.api_key_input.setText(self.settings.value("openai/api_key", "", str))
        saved_model = self.settings.value("openai/model", DEFAULT_GPT_MODEL, str)
        model_index = self.model_combo.findText(saved_model)
        if model_index >= 0:
            self.model_combo.setCurrentIndex(model_index)
        saved_filter = self.settings.value("filters/view", ALL_FILTER, str)
        index = self.filter_combo.findText(saved_filter)
        if index >= 0:
            self.filter_combo.setCurrentIndex(index)
        show_key = self.settings.value("openai/show_key", False, bool)
        if show_key:
            self.api_key_input.setEchoMode(QLineEdit.Normal)
            self.toggle_api_visibility_button.setText("Ukryj klucz")
        else:
            self.api_key_input.setEchoMode(QLineEdit.Password)
            self.toggle_api_visibility_button.setText("Pokaż klucz")

    def _make_text_item(self, text: str, editable: bool = True) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        if editable:
            item.setFlags(item.flags() | Qt.ItemIsEditable)
        else:
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        return item

    def _make_checkbox_item(self, checked: bool) -> QTableWidgetItem:
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        item.setTextAlignment(Qt.AlignCenter)
        return item

    def _set_row_metadata(self, row_index: int, row: CommissionRow) -> None:
        component_item = self.table.item(row_index, 0)
        if component_item is None:
            return
        component_item.setData(PIN_FUNCTION_ROLE, row.pin_function)
        component_item.setData(COMPONENT_VALUE_ROLE, row.component_value)

    def _apply_row_colors(self, row_index: int, status: str) -> None:
        background, foreground = gpt_status_colors(status)
        for column in range(self.table.columnCount()):
            item = self.table.item(row_index, column)
            if item is None:
                continue
            item.setBackground(background)
            item.setForeground(foreground)

    def _build_table_row(self, target_row: int, row: CommissionRow) -> None:
        self.table.insertRow(target_row)
        self.table.setItem(target_row, 0, self._make_text_item(row.component))
        self.table.setItem(target_row, 1, self._make_text_item(row.pin))
        self.table.setItem(target_row, 2, self._make_text_item(row.net))
        self.table.setItem(target_row, 3, self._make_checkbox_item(row.schematic_ok))
        self.table.setItem(target_row, 4, self._make_checkbox_item(row.pcb_ok))
        self.table.setItem(target_row, 5, self._make_text_item(row.gpt_approved))
        self.table.setItem(target_row, 6, self._make_text_item(row.gpt_notes))
        self._set_row_metadata(target_row, row)
        self._apply_row_colors(target_row, row.gpt_approved)

    def _refresh_table(self) -> None:
        self._building_table = True
        self.table.setRowCount(0)
        current_filter = self.filter_combo.currentText()
        for row in self.all_rows or [CommissionRow()]:
            if should_show_row(row, current_filter):
                self._build_table_row(self.table.rowCount(), row)
        self._building_table = False
        if self.table.rowCount() > 0:
            self.table.selectRow(0)
        self._persist_settings()

    def _sync_all_rows_from_table(self) -> None:
        visible_rows = self.collect_visible_rows()
        visible_map = {(row.component, row.pin, row.net): row for row in visible_rows}
        updated_rows: list[CommissionRow] = []
        current_filter = self.filter_combo.currentText()

        for row in self.all_rows:
            key = (row.component, row.pin, row.net)
            if should_show_row(row, current_filter) and key in visible_map:
                updated_rows.append(visible_map[key])
            else:
                updated_rows.append(row)
        self.all_rows = updated_rows

    def add_row(self, row: CommissionRow | None = None) -> None:
        row = row or CommissionRow()
        self._sync_all_rows_from_table()
        self.all_rows.append(row)
        self._refresh_table()
        self._set_status("Dodano nowy wiersz.")

    def remove_selected_row(self) -> None:
        current_row = self.table.currentRow()
        if current_row < 0:
            self._set_status("Wybierz wiersz do usunięcia.")
            return

        row = self.collect_visible_rows()[current_row]
        key = (row.component, row.pin, row.net, row.pin_function, row.component_value)
        self._sync_all_rows_from_table()
        self.all_rows = [
            existing
            for existing in self.all_rows
            if (existing.component, existing.pin, existing.net, existing.pin_function, existing.component_value) != key
        ]
        self._refresh_table()
        self._set_status("Usunięto zaznaczony wiersz.")

    def clear_table(self) -> None:
        result = QMessageBox.question(
            self,
            "Potwierdzenie",
            "Na pewno wyczyścić całą tabelę?",
        )
        if result != QMessageBox.Yes:
            return

        self.all_rows = [CommissionRow()]
        self._refresh_table()
        self._set_status("Tabela została wyczyszczona.")

    def pick_csv_path(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Wybierz plik CSV",
            self.csv_path_input.text().strip() or str(Path.cwd() / "commissioning.csv"),
            "CSV Files (*.csv)",
        )
        if chosen:
            self.csv_path_input.setText(chosen)
            self._persist_settings()
            self._set_status("Ustawiono ścieżkę pliku CSV.")

    def pick_kicad_path(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Wybierz folder projektu KiCad",
            self.kicad_path_input.text().strip() or str(Path.cwd()),
        )
        if chosen:
            self.kicad_path_input.setText(chosen)
            self._persist_settings()
            self.load_from_kicad()

    def on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._building_table:
            return

        self._sync_all_rows_from_table()
        if item.column() in CHECKBOX_COLUMNS:
            self._set_status("Zmieniono status sprawdzenia.")
        else:
            self._set_status("Zapisano zmianę w komórce.")
        self._persist_settings()

    def collect_visible_rows(self) -> list[CommissionRow]:
        rows: list[CommissionRow] = []
        for row_index in range(self.table.rowCount()):
            component_item = self.table.item(row_index, 0)
            pin_item = self.table.item(row_index, 1)
            net_item = self.table.item(row_index, 2)
            schematic_item = self.table.item(row_index, 3)
            pcb_item = self.table.item(row_index, 4)
            gpt_approved_item = self.table.item(row_index, 5)
            gpt_notes_item = self.table.item(row_index, 6)

            rows.append(
                CommissionRow(
                    component=component_item.text().strip() if component_item else "",
                    pin=pin_item.text().strip() if pin_item else "",
                    net=net_item.text().strip() if net_item else "",
                    schematic_ok=bool(schematic_item and schematic_item.checkState() == Qt.Checked),
                    pcb_ok=bool(pcb_item and pcb_item.checkState() == Qt.Checked),
                    gpt_approved=gpt_approved_item.text().strip() if gpt_approved_item else "",
                    gpt_notes=gpt_notes_item.text().strip() if gpt_notes_item else "",
                    pin_function=str(component_item.data(PIN_FUNCTION_ROLE) or "") if component_item else "",
                    component_value=str(component_item.data(COMPONENT_VALUE_ROLE) or "") if component_item else "",
                )
            )
        return rows

    def collect_rows(self) -> list[CommissionRow]:
        self._sync_all_rows_from_table()
        return list(self.all_rows)

    def replace_table_rows(self, rows: list[CommissionRow]) -> None:
        self.all_rows = list(rows or [CommissionRow()])
        self._refresh_table()

    def sort_by_component(self) -> None:
        rows = self.collect_rows()
        rows.sort(key=lambda row: (_component_sort_key(row.component), _pin_sort_key(row.pin), row.net))
        self.replace_table_rows(rows)
        self._set_status("Posortowano po podzespole.")

    def sort_by_net(self) -> None:
        rows = self.collect_rows()
        rows.sort(key=lambda row: (_net_sort_key(row.net), _component_sort_key(row.component), _pin_sort_key(row.pin)))
        self.replace_table_rows(rows)
        self._set_status("Posortowano po necie.")

    def _create_openai_client(self) -> OpenAI | None:
        if OpenAI is None:
            QMessageBox.critical(self, "Brak biblioteki", "Brakuje pakietu `openai` w środowisku projektu.")
            return None

        api_key = os.getenv("OPENAI_API_KEY", "").strip() or self.api_key_input.text().strip()
        if not api_key:
            QMessageBox.critical(
                self,
                "Brak klucza OpenAI",
                "Wpisz OpenAI API key w aplikacji albo ustaw zmienną środowiskową OPENAI_API_KEY.",
            )
            return None

        return OpenAI(api_key=api_key)

    def toggle_api_key_visibility(self) -> None:
        if self.api_key_input.echoMode() == QLineEdit.Password:
            self.api_key_input.setEchoMode(QLineEdit.Normal)
            self.toggle_api_visibility_button.setText("Ukryj klucz")
            self._set_status("Klucz OpenAI jest widoczny.")
        else:
            self.api_key_input.setEchoMode(QLineEdit.Password)
            self.toggle_api_visibility_button.setText("Pokaż klucz")
            self._set_status("Klucz OpenAI jest ukryty.")
        self._persist_settings()

    def clear_api_key(self) -> None:
        self.api_key_input.clear()
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.toggle_api_visibility_button.setText("Pokaż klucz")
        self._persist_settings()
        self._set_status("Wyczyszczono zapisany klucz OpenAI z aplikacji.")

    def _current_gpt_model(self) -> str:
        return self.model_combo.currentText().strip() or DEFAULT_GPT_MODEL

    def _analyze_row_with_gpt(self, client: OpenAI, row: CommissionRow) -> tuple[str, str]:
        prompt = build_gpt_prompt(row)
        response = client.responses.create(model=self._current_gpt_model(), input=prompt)
        output_text = getattr(response, "output_text", "") or ""
        return parse_gpt_json(output_text)

    def _analyze_component_with_gpt(self, client: OpenAI, component: str, rows: list[CommissionRow]) -> tuple[str, str]:
        prompt = build_gpt_component_prompt(component, rows)
        response = client.responses.create(model=self._current_gpt_model(), input=prompt)
        output_text = getattr(response, "output_text", "") or ""
        return parse_gpt_json(output_text)

    def test_openai_connection(self) -> None:
        client = self._create_openai_client()
        if client is None:
            return

        try:
            response = client.responses.create(
                model=self._current_gpt_model(),
                input='Zwróć tylko JSON: {"approved":"YES","notes":"OK"}',
            )
            output_text = getattr(response, "output_text", "") or ""
            approved, notes = parse_gpt_json(output_text)
        except Exception as error:  # pragma: no cover
            QMessageBox.critical(self, "Błąd OpenAI", f"Nie udało się połączyć z OpenAI:\n{error}")
            return

        self._persist_settings()
        QMessageBox.information(
            self,
            "Połączenie OK",
            f"Połączenie działa.\nModel: {self._current_gpt_model()}\nWynik testu: {approved} / {notes}",
        )
        self._set_status(f"Połączenie z OpenAI działa dla modelu {self._current_gpt_model()}.")

    def analyze_selected_component_with_gpt(self) -> None:
        current_row = self.table.currentRow()
        if current_row < 0:
            self._set_status("Wybierz wiersz z podzespołu do analizy GPT.")
            return

        client = self._create_openai_client()
        if client is None:
            return

        visible_rows = self.collect_visible_rows()
        row = visible_rows[current_row]
        rows = self.collect_rows()
        component_rows = [item for item in rows if item.component == row.component]
        approved, notes = self._analyze_component_with_gpt(client, row.component, component_rows)

        for item in rows:
            if item.component == row.component:
                item.gpt_approved = approved
                item.gpt_notes = notes
        self.replace_table_rows(rows)
        self._set_status(f"GPT sprawdził podzespół {row.component}.")

    def analyze_components_with_gpt(self) -> None:
        client = self._create_openai_client()
        if client is None:
            return

        rows = self.collect_rows()
        if not rows:
            self._set_status("Brak wierszy do analizy GPT.")
            return

        grouped: dict[str, list[CommissionRow]] = {}
        for row in rows:
            grouped.setdefault(row.component, []).append(row)

        components = sorted(grouped.keys(), key=_component_sort_key)
        for index, component in enumerate(components):
            approved, notes = self._analyze_component_with_gpt(client, component, grouped[component])
            for row in grouped[component]:
                row.gpt_approved = approved
                row.gpt_notes = notes
            self._set_status(f"GPT sprawdza układ {index + 1} z {len(components)}: {component}")
            QApplication.processEvents()

        ordered_rows: list[CommissionRow] = []
        for component in components:
            component_rows = grouped[component]
            component_rows.sort(key=lambda row: (_pin_sort_key(row.pin), row.net))
            ordered_rows.extend(component_rows)

        self.replace_table_rows(ordered_rows)
        self._set_status(f"GPT sprawdził {len(components)} podzespołów.")

    def _get_report_rows(self) -> list[CommissionRow]:
        rows = self.collect_rows()
        current_filter = self.filter_combo.currentText()
        return [row for row in rows if should_show_row(row, current_filter)]

    def export_gpt_report_csv(self) -> None:
        rows = self._get_report_rows()
        if not rows:
            self._set_status("Brak danych do eksportu raportu CSV.")
            return

        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Eksport raportu GPT do CSV",
            str(Path.cwd() / "gpt_report.csv"),
            "CSV Files (*.csv)",
        )
        if not chosen:
            return

        path = Path(chosen)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(["Podzespół", "PIN", "NET", "Funkcja pinu", "Wartość podzespołu", "GPT Approved", "GPT Uwagi"])
            for row in rows:
                writer.writerow([
                    row.component,
                    row.pin,
                    row.net,
                    row.pin_function,
                    row.component_value,
                    row.gpt_approved,
                    row.gpt_notes,
                ])

        self._set_status(f"Wyeksportowano raport CSV: {path}")

    def export_gpt_report_html(self) -> None:
        rows = self._get_report_rows()
        if not rows:
            self._set_status("Brak danych do eksportu raportu HTML.")
            return

        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Eksport raportu GPT do HTML",
            str(Path.cwd() / "gpt_report.html"),
            "HTML Files (*.html)",
        )
        if not chosen:
            return

        path = Path(chosen)
        path.parent.mkdir(parents=True, exist_ok=True)
        html = rows_to_html(rows, f"Raport GPT - {self.filter_combo.currentText()}")
        path.write_text(html, encoding="utf-8")
        self._set_status(f"Wyeksportowano raport HTML: {path}")

    def load_from_kicad(self) -> None:
        source_path = self.kicad_path_input.text().strip()
        if not source_path:
            QMessageBox.critical(self, "Brak ścieżki", "Podaj ścieżkę projektu KiCad albo folder projektu.")
            return

        try:
            resolved_path = resolve_kicad_path(source_path)
            pcb_path = resolve_pcb_path(source_path)
        except ValueError as error:
            QMessageBox.critical(self, "Niepoprawny plik", str(error))
            return

        if not pcb_path.exists():
            QMessageBox.critical(self, "Brak pliku", f"Nie znaleziono pliku PCB:\n{pcb_path}")
            return

        existing_state = {
            (row.component, row.pin, row.net): (
                row.schematic_ok,
                row.pcb_ok,
                row.gpt_approved,
                row.gpt_notes,
            )
            for row in self.collect_rows()
        }

        imported_rows = parse_pcb_commission_rows(pcb_path)
        for row in imported_rows:
            state = existing_state.get((row.component, row.pin, row.net))
            if state:
                row.schematic_ok, row.pcb_ok, row.gpt_approved, row.gpt_notes = state

        self.replace_table_rows(imported_rows)
        self.kicad_path_input.setText(str(resolved_path))
        self._persist_settings()
        self._set_status(f"Zaciągnięto {len(imported_rows)} połączeń z {pcb_path.name}.")

    def save_csv(self) -> None:
        csv_path = self.csv_path_input.text().strip()
        if not csv_path:
            QMessageBox.critical(self, "Brak ścieżki", "Podaj ścieżkę pliku CSV.")
            return

        path = Path(csv_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow([META_MARKER, "kicad_project_path", self.kicad_path_input.text().strip()])
            writer.writerow(CSV_HEADERS)
            for row in self.collect_rows():
                writer.writerow(row.as_csv_row())

        self._persist_settings()
        self._set_status(f"Zapisano CSV: {path}")

    def load_csv(self) -> None:
        csv_path = self.csv_path_input.text().strip()
        if not csv_path:
            QMessageBox.critical(self, "Brak ścieżki", "Podaj ścieżkę pliku CSV.")
            return

        path = Path(csv_path)
        if not path.exists():
            QMessageBox.critical(self, "Brak pliku", f"Plik nie istnieje:\n{path}")
            return

        rows: list[CommissionRow] = []
        kicad_path = ""

        with path.open("r", newline="", encoding="utf-8") as file:
            reader = csv.reader(file)
            header_consumed = False
            for raw_row in reader:
                if not raw_row:
                    continue
                if raw_row[0] == META_MARKER:
                    if len(raw_row) >= 3 and raw_row[1] == "kicad_project_path":
                        kicad_path = raw_row[2]
                    continue
                if not header_consumed:
                    header_consumed = True
                    continue
                rows.append(CommissionRow.from_csv_row(raw_row))

        self.replace_table_rows(rows)
        self.kicad_path_input.setText(kicad_path)
        self._persist_settings()
        self._set_status(f"Wczytano CSV: {path}")


def main() -> None:
    app = QApplication(sys.argv)
    window = CommissioningWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
