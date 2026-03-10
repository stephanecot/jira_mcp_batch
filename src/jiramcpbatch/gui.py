from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import ssl
import sys
import traceback
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

LOG_FILE = Path(__file__).resolve().parents[2] / "debug.log"
logging.basicConfig(
    filename=str(LOG_FILE),
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("jiramcpbatch-gui")

from PyQt6.QtCore import QThread, QTimer, pyqtSignal, Qt
from PyQt6.QtGui import QBrush, QColor, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from copilot import CopilotClient, PermissionHandler

from jiramcpbatch.agent import build_mcp_config, create_client, parse_ticket_keys


# ---------------------------------------------------------------------------
# Worker thread – runs asyncio operations off the GUI thread
# ---------------------------------------------------------------------------

class TestConnectionWorker(QThread):
    """Test Jira connection via REST API in a background thread."""

    success = pyqtSignal(str)  # display name
    error = pyqtSignal(str)

    def __init__(self, jira_url: str, jira_username: str, jira_token: str):
        super().__init__()
        self.jira_url = jira_url.rstrip("/")
        self.jira_username = jira_username
        self.jira_token = jira_token

    def _do_request(self, url: str, credentials: str) -> dict:
        req = Request(url, headers={
            "Authorization": f"Basic {credentials}",
            "Accept": "application/json",
        })
        ctx = ssl._create_unverified_context()
        with urlopen(req, timeout=15, context=ctx) as resp:
            return json.loads(resp.read())

    def run(self):
        logger.info("Test connexion Jira: %s (user: %s)", self.jira_url, self.jira_username)
        credentials = base64.b64encode(
            f"{self.jira_username}:{self.jira_token}".encode()
        ).decode()
        url = f"{self.jira_url}/rest/api/2/myself"
        try:
            data = self._do_request(url, credentials)
            display_name = data.get("displayName", self.jira_username)
            logger.info("Connexion OK: %s", display_name)
            self.success.emit(display_name)
        except HTTPError as e:
            logger.error("HTTPError %s: %s\n%s", e.code, e.reason, traceback.format_exc())
            if e.code == 401:
                self.error.emit("Authentification echouee (401). Verifiez le username et le token API.")
            elif e.code == 403:
                self.error.emit("Acces interdit (403). Verifiez les permissions du token.")
            else:
                self.error.emit(f"Erreur HTTP {e.code}: {e.reason}")
        except URLError as e:
            logger.error("URLError: %s\n%s", e.reason, traceback.format_exc())
            self.error.emit(f"Erreur reseau: {e.reason}\nVerifiez l'URL Jira et votre connexion internet.")
        except Exception as e:
            logger.error("Exception: %s\n%s", e, traceback.format_exc())
            self.error.emit(str(e))


class DiscoverWorker(QThread):
    """Discover Jira tickets in a background thread."""

    log = pyqtSignal(str)
    tickets_found = pyqtSignal(list)  # list[str] of ticket keys
    ticket_summaries = pyqtSignal(dict)  # {key: summary}
    ticket_dates = pyqtSignal(dict)  # {key: date_str}
    error = pyqtSignal(str)

    def __init__(
        self,
        codebase_path: str,
        jira_url: str,
        jira_username: str,
        jira_token: str,
        model: str,
        jql: str,
        max_tickets: int,
    ):
        super().__init__()
        self.codebase_path = codebase_path
        self.jira_url = jira_url
        self.jira_username = jira_username
        self.jira_token = jira_token
        self.model = model
        self.jql = jql
        self.max_tickets = max_tickets

    def run(self):
        try:
            asyncio.run(self._discover())
        except Exception as exc:
            self.error.emit(str(exc))

    async def _discover(self):
        from jiramcpbatch.prompts import DISCOVERY_PROMPT

        client = await create_client(self.codebase_path)
        mcp_config = build_mcp_config(self.jira_url, self.jira_username, self.jira_token)

        done = asyncio.Event()
        collected: list[str] = []

        def on_event(event):
            etype = event.type.value
            if etype == "assistant.message_delta":
                delta = event.data.delta_content or ""
                self.log.emit(delta)
                collected.append(delta)
            elif etype == "assistant.message":
                self.log.emit(event.data.content)
                collected.append(event.data.content)
            elif etype == "session.idle":
                done.set()
            elif etype == "session.error":
                self.log.emit(f"\n[ERREUR] {event.data}")
                done.set()

        session = await client.create_session({
            "model": self.model,
            "streaming": True,
            "mcp_servers": mcp_config,
            "on_permission_request": PermissionHandler.approve_all,
        })
        session.on(on_event)

        prompt = DISCOVERY_PROMPT.format(jql=self.jql, max_tickets=self.max_tickets)
        await session.send({"prompt": prompt})
        await done.wait()
        await session.destroy()
        await client.stop()

        full_text = "".join(collected)
        keys = parse_ticket_keys(full_text)[: self.max_tickets]
        self.tickets_found.emit(keys)

        # Parse summaries from discovery output (each line has KEY - Summary)
        summaries = {}
        for line in full_text.split("\n"):
            for key in keys:
                if key in line:
                    # Extract text after the key
                    after_key = line.split(key, 1)[1].strip().lstrip(":-–").strip()
                    # Take first segment (before status/priority separators)
                    parts = re.split(r"\s+[-–|]\s+", after_key, maxsplit=1)
                    summary = parts[0].strip() if parts else after_key
                    if summary and key not in summaries:
                        summaries[key] = summary
        self.ticket_summaries.emit(summaries)

        # Parse dates (YYYY-MM-DD) from discovery output
        dates = {}
        for line in full_text.split("\n"):
            for key in keys:
                if key in line and key not in dates:
                    date_match = re.search(r"\d{4}-\d{2}-\d{2}", line)
                    if date_match:
                        dates[key] = date_match.group()
        self.ticket_dates.emit(dates)


class ProcessWorker(QThread):
    """Process selected tickets in a background thread."""

    log = pyqtSignal(str)
    ticket_started = pyqtSignal(str)
    ticket_done = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(
        self,
        codebase_path: str,
        jira_url: str,
        jira_username: str,
        jira_token: str,
        model: str,
        ticket_keys: list[str],
        dry_run: bool,
    ):
        super().__init__()
        self.codebase_path = codebase_path
        self.jira_url = jira_url
        self.jira_username = jira_username
        self.jira_token = jira_token
        self.model = model
        self.ticket_keys = ticket_keys
        self.dry_run = dry_run

    def run(self):
        try:
            asyncio.run(self._process_all())
        except Exception as exc:
            self.error.emit(str(exc))

    async def _process_all(self):
        from jiramcpbatch.prompts import TICKET_PROCESSING_PROMPT

        client = await create_client(self.codebase_path)
        mcp_config = build_mcp_config(self.jira_url, self.jira_username, self.jira_token)

        for i, key in enumerate(self.ticket_keys, 1):
            self.ticket_started.emit(key)
            self.log.emit(f"\n{'='*60}\n")
            self.log.emit(f"=== Ticket {i}/{len(self.ticket_keys)}: {key} ===\n")
            self.log.emit(f"{'='*60}\n\n")

            done = asyncio.Event()

            def on_event(event, _done=done):
                etype = event.type.value
                if etype == "assistant.message_delta":
                    delta = event.data.delta_content or ""
                    self.log.emit(delta)
                elif etype == "assistant.message":
                    self.log.emit(event.data.content)
                elif etype == "session.idle":
                    _done.set()
                elif etype == "session.error":
                    self.log.emit(f"\n[ERREUR] {event.data}")
                    _done.set()

            session = await client.create_session({
                "model": self.model,
                "streaming": True,
                "mcp_servers": mcp_config,
                "on_permission_request": PermissionHandler.approve_all,
            })
            session.on(on_event)

            dry_run_instruction = (
                "IMPORTANT: This is a DRY RUN. Only describe what you would change, "
                "do NOT edit any files."
                if self.dry_run
                else ""
            )
            prompt = TICKET_PROCESSING_PROMPT.format(
                ticket_key=key,
                dry_run_instruction=dry_run_instruction,
            )
            await session.send({"prompt": prompt})
            await done.wait()
            await session.destroy()

            self.ticket_done.emit(key)

        await client.stop()


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class FetchTicketWorker(QThread):
    """Fetch a single ticket's details via MCP (CopilotClient + jira_get_issue)."""

    success = pyqtSignal(str, str)  # ticket_key, text content
    error = pyqtSignal(str)

    def __init__(
        self,
        codebase_path: str,
        jira_url: str,
        jira_username: str,
        jira_token: str,
        model: str,
        ticket_key: str,
    ):
        super().__init__()
        self.codebase_path = codebase_path
        self.jira_url = jira_url
        self.jira_username = jira_username
        self.jira_token = jira_token
        self.model = model
        self.ticket_key = ticket_key

    def run(self):
        try:
            asyncio.run(self._fetch())
        except Exception as exc:
            logger.error("FetchTicket error: %s\n%s", exc, traceback.format_exc())
            self.error.emit(str(exc))

    async def _fetch(self):
        logger.info("Fetch ticket via MCP: %s", self.ticket_key)
        client = await create_client(self.codebase_path)
        mcp_config = build_mcp_config(self.jira_url, self.jira_username, self.jira_token)

        done = asyncio.Event()
        collected: list[str] = []

        def on_event(event):
            etype = event.type.value
            if etype == "assistant.message_delta":
                collected.append(event.data.delta_content or "")
            elif etype == "assistant.message":
                collected.append(event.data.content)
            elif etype == "session.idle":
                done.set()
            elif etype == "session.error":
                done.set()

        session = await client.create_session({
            "model": self.model,
            "streaming": True,
            "mcp_servers": mcp_config,
            "on_permission_request": PermissionHandler.approve_all,
        })
        session.on(on_event)

        prompt = (
            f"Use the jira_get_issue tool to read ticket {self.ticket_key}. "
            f"Show: ticket key, summary, status, priority, assignee, "
            f"and the full description."
        )
        await session.send({"prompt": prompt})
        await done.wait()
        await session.destroy()
        await client.stop()

        full_text = "".join(collected)
        logger.info("Ticket %s fetched OK via MCP", self.ticket_key)
        self.success.emit(self.ticket_key, full_text)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        from importlib.metadata import version, PackageNotFoundError
        try:
            app_version = version("jiramcpbatch")
        except PackageNotFoundError:
            app_version = "dev"
        self.setWindowTitle(f"Jira MCP Batch v{app_version}")
        self.setMinimumSize(1400, 850)
        self.resize(1600, 950)
        self._worker: QThread | None = None
        self._ticket_keys: list[str] = []
        self._processed_keys: set[str] = set()
        self._ticket_cache: dict[str, str] = {}  # ticket_key -> detail text

        # Auto mode timer
        self._auto_timer = QTimer(self)
        self._auto_timer.timeout.connect(self._on_auto_tick)

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(16, 16, 16, 8)
        layout.setSpacing(12)

        # -- Connection settings --
        settings_group = QGroupBox("Connexion Jira")
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(12)

        input_height = 40

        self.jira_url = QLineEdit(os.environ.get("JIRA_URL", ""))
        self.jira_url.setPlaceholderText("https://monequipe.atlassian.net")
        self.jira_url.setMinimumHeight(input_height)
        self.jira_url.setMinimumWidth(600)
        form.addRow("URL Jira :", self.jira_url)

        self.jira_username = QLineEdit(os.environ.get("JIRA_USERNAME", ""))
        self.jira_username.setPlaceholderText("email@example.com")
        self.jira_username.setMinimumHeight(input_height)
        self.jira_username.setMinimumWidth(600)
        form.addRow("Utilisateur :", self.jira_username)

        self.jira_token = QLineEdit(os.environ.get("JIRA_API_TOKEN", ""))
        self.jira_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.jira_token.setPlaceholderText("Token API Jira")
        self.jira_token.setMinimumHeight(input_height)
        self.jira_token.setMinimumWidth(600)
        form.addRow("Token API :", self.jira_token)

        codebase_row = QHBoxLayout()
        default_codebase = os.environ.get("CODEBASE_PATH", "default_app")
        self.codebase_path = QLineEdit(default_codebase)
        self.codebase_path.setMinimumHeight(input_height)
        self.codebase_path.setMinimumWidth(500)
        browse_btn = QPushButton("Parcourir...")
        browse_btn.setMinimumHeight(input_height)
        browse_btn.clicked.connect(self._browse_codebase)
        codebase_row.addWidget(self.codebase_path)
        codebase_row.addWidget(browse_btn)
        form.addRow("Codebase :", codebase_row)

        self.jql_input = QLineEdit("status = 'To Do' ORDER BY created DESC")
        self.jql_input.setMinimumHeight(input_height)
        self.jql_input.setMinimumWidth(600)
        form.addRow("JQL :", self.jql_input)

        options_row = QHBoxLayout()

        options_row.addWidget(QLabel("Max tickets :"))
        self.max_tickets = QSpinBox()
        self.max_tickets.setRange(1, 50)
        self.max_tickets.setValue(5)
        self.max_tickets.setMinimumHeight(input_height)
        options_row.addWidget(self.max_tickets)

        options_row.addWidget(QLabel("Modele :"))
        self.model_combo = QComboBox()
        self.model_combo.setMinimumHeight(input_height)
        self.model_combo.addItems([
            "gpt5-mini (gratuit)",
            "claude-sonnet-4-6",
            "claude-opus-4-6",
            "claude-haiku-4-5-20251001",
        ])
        options_row.addWidget(self.model_combo)

        self.dry_run_cb = QCheckBox("Dry Run")
        options_row.addWidget(self.dry_run_cb)

        options_row.addStretch()
        form.addRow(options_row)

        auto_row = QHBoxLayout()
        self.auto_cb = QCheckBox("Mode Auto")
        self.auto_cb.setToolTip("Rechercher automatiquement les nouveaux tickets")
        auto_row.addWidget(self.auto_cb)
        auto_row.addWidget(QLabel("Intervalle (s) :"))
        self.auto_interval = QSpinBox()
        self.auto_interval.setRange(10, 3600)
        self.auto_interval.setValue(60)
        self.auto_interval.setMinimumHeight(input_height)
        auto_row.addWidget(self.auto_interval)
        self.auto_status_label = QLabel("")
        self.auto_status_label.setStyleSheet("color: #98a2b3; font-style: italic;")
        auto_row.addWidget(self.auto_status_label)
        auto_row.addStretch()
        form.addRow(auto_row)

        settings_group.setLayout(form)
        layout.addWidget(settings_group)

        self.auto_cb.toggled.connect(self._on_auto_toggled)

        # -- Test + Discover buttons --
        btn_top_row = QHBoxLayout()
        self.test_btn = QPushButton("  Tester la connexion  ")
        self.test_btn.setStyleSheet("""
            QPushButton {
                background-color: #ffffff; color: #344054;
                border: 1px solid #d0d5dd; border-radius: 8px;
                font-weight: 500; padding: 10px 24px;
            }
            QPushButton:hover { background-color: #f9fafb; border-color: #98a2b3; }
            QPushButton:pressed { background-color: #f2f4f7; }
        """)
        self.test_btn.clicked.connect(self._on_test_connection)
        btn_top_row.addWidget(self.test_btn)
        self.discover_btn = QPushButton("  Rechercher les tickets  ")
        self.discover_btn.setStyleSheet("""
            QPushButton {
                background-color: #528bff; color: #ffffff;
                border: none; border-radius: 8px;
                font-weight: 600; padding: 10px 28px;
            }
            QPushButton:hover { background-color: #3d6fe0; }
            QPushButton:pressed { background-color: #2d5bc7; }
            QPushButton:disabled { background-color: #b0c4ff; }
        """)
        self.discover_btn.clicked.connect(self._on_discover)
        btn_top_row.addWidget(self.discover_btn)
        btn_top_row.addStretch()
        layout.addLayout(btn_top_row)

        # -- Main splitter: top (table + detail) / bottom (log) --
        main_splitter = QSplitter(Qt.Orientation.Vertical)

        # -- Horizontal splitter: table left, detail right --
        h_splitter = QSplitter(Qt.Orientation.Horizontal)

        # Tickets table (left)
        tickets_widget = QWidget()
        tickets_layout = QVBoxLayout(tickets_widget)
        tickets_layout.setContentsMargins(0, 0, 0, 0)

        self.ticket_table = QTableWidget(0, 4)
        self.ticket_table.setHorizontalHeaderLabels(["Cle", "Nom", "Date", "Statut"])
        header = self.ticket_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.ticket_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.ticket_table.setAlternatingRowColors(True)
        self.ticket_table.verticalHeader().setVisible(False)
        self.ticket_table.setShowGrid(False)
        self.ticket_table.cellClicked.connect(self._on_ticket_click)
        self.ticket_table.cellDoubleClicked.connect(self._on_ticket_double_click)
        tickets_layout.addWidget(self.ticket_table)

        # Action buttons
        btn_row = QHBoxLayout()
        select_all_btn = QPushButton("Tout selectionner")
        select_all_btn.clicked.connect(self._select_all)
        deselect_all_btn = QPushButton("Tout deselectionner")
        deselect_all_btn.clicked.connect(self._deselect_all)
        self.apply_btn = QPushButton("  Appliquer la selection  ")
        self.apply_btn.setStyleSheet("""
            QPushButton {
                background-color: #12b76a; color: #ffffff;
                border: none; border-radius: 8px;
                font-weight: 600; padding: 10px 24px;
            }
            QPushButton:hover { background-color: #0e9f5c; }
            QPushButton:pressed { background-color: #0b8a4f; }
            QPushButton:disabled { background-color: #a6f4c5; color: #ffffff; }
        """)
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._on_apply)
        btn_row.addWidget(select_all_btn)
        btn_row.addWidget(deselect_all_btn)
        btn_row.addStretch()
        btn_row.addWidget(self.apply_btn)
        tickets_layout.addLayout(btn_row)

        h_splitter.addWidget(tickets_widget)

        # Ticket detail panel (right)
        detail_widget = QWidget()
        detail_layout = QVBoxLayout(detail_widget)
        detail_layout.setContentsMargins(4, 0, 0, 0)
        detail_layout.setSpacing(8)

        self.detail_header = QLabel("Cliquez sur un ticket pour voir son contenu")
        self.detail_header.setWordWrap(True)
        self.detail_header.setStyleSheet(
            "font-size: 15px; font-weight: 600; color: #1d2939; "
            "padding: 10px 12px; background-color: #f9fafb; "
            "border: 1px solid #e4e7ec; border-radius: 8px;"
        )
        detail_layout.addWidget(self.detail_header)

        self.detail_text = QTextEdit()
        self.detail_text.setObjectName("detailText")
        self.detail_text.setReadOnly(True)
        self.detail_text.setFont(QFont("Menlo", 12))
        self.detail_text.setPlaceholderText("Contenu du ticket...")
        detail_layout.addWidget(self.detail_text)

        self.apply_single_btn = QPushButton("  Appliquer ce ticket  ")
        self.apply_single_btn.setStyleSheet("""
            QPushButton {
                background-color: #12b76a; color: #ffffff;
                border: none; border-radius: 8px;
                font-weight: 600; padding: 10px 24px;
            }
            QPushButton:hover { background-color: #0e9f5c; }
            QPushButton:pressed { background-color: #0b8a4f; }
            QPushButton:disabled { background-color: #a6f4c5; color: #ffffff; }
        """)
        self.apply_single_btn.setEnabled(False)
        self.apply_single_btn.clicked.connect(self._on_apply_detail)
        detail_layout.addWidget(self.apply_single_btn)

        h_splitter.addWidget(detail_widget)
        h_splitter.setStretchFactor(0, 1)
        h_splitter.setStretchFactor(1, 1)

        main_splitter.addWidget(h_splitter)

        # Log output (bottom)
        self.log_output = QTextEdit()
        self.log_output.setObjectName("logOutput")
        self.log_output.setReadOnly(True)
        self.log_output.setFont(QFont("Menlo", 12))
        main_splitter.addWidget(self.log_output)

        main_splitter.setStretchFactor(0, 2)
        main_splitter.setStretchFactor(1, 1)
        layout.addWidget(main_splitter)

        # Status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Pret")

    # -- helpers --

    @staticmethod
    def _make_item(text: str) -> QTableWidgetItem:
        """Create a read-only table item with dark text."""
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setForeground(QBrush(QColor("#1d2939")))
        return item

    _STATUS_COLORS = {
        "En attente": "#667085",   # gray
        "Chargement...": "#667085",
        "En cours...": "#f79009",  # orange
        "Termine": "#12b76a",      # green
        "Erreur": "#f04438",       # red
    }

    def _make_status_item(self, status: str) -> QTableWidgetItem:
        """Create a colored status item."""
        item = QTableWidgetItem(status)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        color = self._STATUS_COLORS.get(status, "#1d2939")
        item.setForeground(QBrush(QColor(color)))
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        return item

    def _selected_model(self) -> str:
        return self.model_combo.currentText().split(" (")[0]

    def _browse_codebase(self):
        path = QFileDialog.getExistingDirectory(self, "Choisir le dossier codebase")
        if path:
            self.codebase_path.setText(path)

    def _validate_jira_fields(self) -> str | None:
        if not self.jira_url.text().strip():
            return "L'URL Jira est requise."
        if not self.jira_username.text().strip():
            return "Le nom d'utilisateur est requis."
        if not self.jira_token.text().strip():
            return "Le token API est requis."
        return None

    def _validate_all_fields(self) -> str | None:
        err = self._validate_jira_fields()
        if err:
            return err
        codebase = Path(self.codebase_path.text().strip())
        if not codebase.is_dir():
            return f"Le chemin codebase n'est pas un dossier valide : {codebase}"
        return None

    def _set_busy(self, busy: bool):
        self.discover_btn.setEnabled(not busy)
        self.apply_btn.setEnabled(not busy and len(self._ticket_keys) > 0)

    def _append_log(self, text: str):
        cursor = self.log_output.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(text)
        self.log_output.setTextCursor(cursor)
        self.log_output.ensureCursorVisible()

    def _select_all(self):
        for row in range(self.ticket_table.rowCount()):
            cb = self.ticket_table.cellWidget(row, 0)
            if isinstance(cb, QCheckBox):
                cb.setChecked(True)

    def _deselect_all(self):
        for row in range(self.ticket_table.rowCount()):
            cb = self.ticket_table.cellWidget(row, 0)
            if isinstance(cb, QCheckBox):
                cb.setChecked(False)

    def _selected_keys(self) -> list[str]:
        keys = []
        for row in range(self.ticket_table.rowCount()):
            cb = self.ticket_table.cellWidget(row, 0)
            if isinstance(cb, QCheckBox) and cb.isChecked():
                keys.append(cb.text())
        return keys

    # -- discover --

    def _on_discover(self):
        err = self._validate_jira_fields()
        if err:
            QMessageBox.warning(self, "Champ manquant", err)
            return

        self._set_busy(True)
        self.log_output.clear()
        self.ticket_table.setRowCount(0)
        self._ticket_keys = []
        self._ticket_cache.clear()
        self.status_bar.showMessage("Recherche des tickets en cours...")

        worker = DiscoverWorker(
            codebase_path=str(Path.cwd()),
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
            model=self._selected_model(),
            jql=self.jql_input.text().strip(),
            max_tickets=self.max_tickets.value(),
        )
        worker.log.connect(self._append_log)
        worker.tickets_found.connect(self._on_tickets_found)
        worker.ticket_summaries.connect(self._on_summaries_fetched)
        worker.ticket_dates.connect(self._on_dates_fetched)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(lambda: self._set_busy(False))
        self._worker = worker
        worker.start()

    def _on_tickets_found(self, keys: list[str]):
        self._ticket_keys = keys
        self.ticket_table.setRowCount(len(keys))
        for row, key in enumerate(keys):
            cb = QCheckBox(key)
            cb.setChecked(True)
            cb.setStyleSheet("color: #1d2939;")
            self.ticket_table.setCellWidget(row, 0, cb)
            self.ticket_table.setItem(row, 1, self._make_item("Chargement..."))
            self.ticket_table.setItem(row, 2, self._make_item(""))
            self.ticket_table.setItem(row, 3, self._make_status_item("En attente"))
        self.apply_btn.setEnabled(len(keys) > 0)
        self.status_bar.showMessage(f"{len(keys)} ticket(s) trouve(s)")

    def _on_summaries_fetched(self, summaries: dict):
        logger.info("_on_summaries_fetched called with %d entries", len(summaries))
        for row in range(self.ticket_table.rowCount()):
            cb = self.ticket_table.cellWidget(row, 0)
            if isinstance(cb, QCheckBox):
                key = cb.text()
                summary = summaries.get(key, "—")
                self.ticket_table.setItem(row, 1, self._make_item(summary))

    def _on_dates_fetched(self, dates: dict):
        for row in range(self.ticket_table.rowCount()):
            cb = self.ticket_table.cellWidget(row, 0)
            if isinstance(cb, QCheckBox):
                key = cb.text()
                date_str = dates.get(key, "")
                self.ticket_table.setItem(row, 2, self._make_item(date_str))

    # -- apply --

    def _on_apply(self):
        selected = self._selected_keys()
        if not selected:
            QMessageBox.information(self, "Selection vide", "Aucun ticket selectionne.")
            return

        self._set_busy(True)
        self.status_bar.showMessage("Traitement en cours...")

        codebase = str(Path(self.codebase_path.text().strip()).resolve())

        worker = ProcessWorker(
            codebase_path=codebase,
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
            model=self._selected_model(),
            ticket_keys=selected,
            dry_run=self.dry_run_cb.isChecked(),
        )
        worker.log.connect(self._append_log)
        worker.ticket_started.connect(
            lambda key: self._update_ticket_status(key, "En cours...")
        )
        worker.ticket_done.connect(
            lambda key: self._update_ticket_status(key, "Termine")
        )
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(lambda: self._set_busy(False))
        worker.finished.connect(lambda: self.status_bar.showMessage("Traitement termine"))
        self._worker = worker
        worker.start()

    def _update_ticket_status(self, key: str, status: str):
        for row in range(self.ticket_table.rowCount()):
            cb = self.ticket_table.cellWidget(row, 0)
            if isinstance(cb, QCheckBox) and cb.text() == key:
                self.ticket_table.setItem(row, 3, self._make_status_item(status))
                break

    # -- ticket detail (right panel) --

    def _on_ticket_click(self, row: int, _col: int):
        cb = self.ticket_table.cellWidget(row, 0)
        if not isinstance(cb, QCheckBox):
            return
        ticket_key = cb.text()
        self._fetch_ticket_detail(ticket_key)

    def _on_ticket_double_click(self, row: int, _col: int):
        # Double-click also loads detail (click already handled)
        pass

    def _fetch_ticket_detail(self, ticket_key: str):
        # Return cached result if available
        if ticket_key in self._ticket_cache:
            self._on_ticket_fetched(ticket_key, self._ticket_cache[ticket_key])
            return

        err = self._validate_jira_fields()
        if err:
            QMessageBox.warning(self, "Champ manquant", err)
            return

        self.detail_header.setText(f"<b>{ticket_key}</b> — Chargement...")
        self.detail_text.clear()
        self.apply_single_btn.setEnabled(False)
        self.status_bar.showMessage(f"Chargement de {ticket_key}...")

        worker = FetchTicketWorker(
            codebase_path=str(Path.cwd()),
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
            model=self._selected_model(),
            ticket_key=ticket_key,
        )
        worker.success.connect(self._on_ticket_fetched)
        worker.error.connect(lambda msg: QMessageBox.critical(self, "Erreur", msg))
        worker.finished.connect(lambda: self.status_bar.showMessage("Pret"))
        self._fetch_worker = worker
        worker.start()

    def _on_ticket_fetched(self, ticket_key: str, text: str):
        self._ticket_cache[ticket_key] = text
        self.detail_header.setText(f"<b>{ticket_key}</b>")
        self.detail_text.setPlainText(text)
        self._detail_ticket_key = ticket_key
        self.apply_single_btn.setEnabled(True)

    def _on_apply_detail(self):
        key = getattr(self, "_detail_ticket_key", None)
        if not key:
            return
        err = self._validate_all_fields()
        if err:
            QMessageBox.warning(self, "Champ manquant", err)
            return

        self._set_busy(True)
        self.status_bar.showMessage(f"Traitement de {key}...")

        codebase = str(Path(self.codebase_path.text().strip()).resolve())
        worker = ProcessWorker(
            codebase_path=codebase,
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
            model=self._selected_model(),
            ticket_keys=[key],
            dry_run=self.dry_run_cb.isChecked(),
        )
        worker.log.connect(self._append_log)
        worker.ticket_started.connect(
            lambda k: self._update_ticket_status(k, "En cours...")
        )
        worker.ticket_done.connect(
            lambda k: self._update_ticket_status(k, "Termine")
        )
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(lambda: self._set_busy(False))
        worker.finished.connect(lambda: self.status_bar.showMessage("Traitement termine"))
        self._worker = worker
        worker.start()

    # -- test connection --

    def _on_test_connection(self):
        err = self._validate_jira_fields()
        if err:
            QMessageBox.warning(self, "Champ manquant", err)
            return

        self.test_btn.setEnabled(False)
        self.status_bar.showMessage("Test de connexion en cours...")

        worker = TestConnectionWorker(
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
        )
        worker.success.connect(self._on_test_success)
        worker.error.connect(self._on_test_error)
        worker.finished.connect(lambda: self.test_btn.setEnabled(True))
        self._worker = worker
        worker.start()

    def _on_test_success(self, display_name: str):
        self.status_bar.showMessage("Connexion OK")
        QMessageBox.information(
            self,
            "Connexion reussie",
            f"Connecte en tant que : {display_name}",
        )

    def _on_test_error(self, msg: str):
        self.status_bar.showMessage("Echec de connexion")
        QMessageBox.critical(self, "Echec de connexion", msg)

    # -- auto mode --

    def _on_auto_toggled(self, checked: bool):
        if checked:
            err = self._validate_all_fields()
            if err:
                QMessageBox.warning(self, "Champ manquant", err)
                self.auto_cb.setChecked(False)
                return
            interval_ms = self.auto_interval.value() * 1000
            self._auto_timer.start(interval_ms)
            self._processed_keys.clear()
            self.auto_status_label.setText("Auto actif")
            self.auto_status_label.setStyleSheet("color: #12b76a; font-weight: 600; font-style: normal;")
            self.status_bar.showMessage(f"Mode auto active (toutes les {self.auto_interval.value()}s)")
            # Lancer une premiere recherche immediatement
            self._on_auto_tick()
        else:
            self._auto_timer.stop()
            self.auto_status_label.setText("")
            self.status_bar.showMessage("Mode auto desactive")

    def _on_auto_tick(self):
        if self._worker and self._worker.isRunning():
            return  # skip if a worker is already running
        self._append_log(f"\n--- Auto: recherche de nouveaux tickets ---\n")
        self.status_bar.showMessage("Auto: recherche en cours...")
        self._auto_pending_keys: list[str] = []

        worker = DiscoverWorker(
            codebase_path=str(Path.cwd()),
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
            model=self._selected_model(),
            jql=self.jql_input.text().strip(),
            max_tickets=self.max_tickets.value(),
        )
        worker.log.connect(self._append_log)
        worker.tickets_found.connect(self._on_auto_tickets_found)
        worker.ticket_summaries.connect(self._on_summaries_fetched)
        worker.ticket_dates.connect(self._on_dates_fetched)
        worker.error.connect(self._on_worker_error)
        # Wait for DiscoverWorker to fully finish before starting processing
        worker.finished.connect(self._on_auto_discover_finished)
        self._worker = worker
        self._discover_worker = worker  # keep reference alive
        worker.start()

    def _on_auto_tickets_found(self, keys: list[str]):
        new_keys = [k for k in keys if k not in self._processed_keys]
        # Update table with all keys
        self._on_tickets_found(keys)
        # Save pending keys — processing starts after DiscoverWorker finishes
        self._auto_pending_keys = new_keys
        if not new_keys:
            self._append_log("Auto: aucun nouveau ticket.\n")

    def _on_auto_discover_finished(self):
        """Called when DiscoverWorker is fully done. Start processing new tickets."""
        self._discover_worker = None  # release reference
        new_keys = getattr(self, "_auto_pending_keys", [])
        if not new_keys:
            self.status_bar.showMessage(
                f"Auto: aucun nouveau ticket. Prochaine recherche dans {self.auto_interval.value()}s"
            )
            return

        self._append_log(f"Auto: {len(new_keys)} nouveau(x) ticket(s): {', '.join(new_keys)}\n")
        self.status_bar.showMessage(f"Auto: traitement de {len(new_keys)} ticket(s)...")
        logger.info("Auto: starting ProcessWorker for %s", new_keys)

        codebase = str(Path(self.codebase_path.text().strip()).resolve())
        worker = ProcessWorker(
            codebase_path=codebase,
            jira_url=self.jira_url.text().strip(),
            jira_username=self.jira_username.text().strip(),
            jira_token=self.jira_token.text().strip(),
            model=self._selected_model(),
            ticket_keys=new_keys,
            dry_run=self.dry_run_cb.isChecked(),
        )
        worker.log.connect(self._append_log)
        worker.ticket_started.connect(
            lambda key: self._update_ticket_status(key, "En cours...")
        )
        worker.ticket_done.connect(
            lambda key: self._update_ticket_status(key, "Termine")
        )
        worker.ticket_done.connect(lambda key: self._processed_keys.add(key))
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(
            lambda: self.status_bar.showMessage(
                f"Auto: termine. Prochaine recherche dans {self.auto_interval.value()}s"
            )
        )
        self._worker = worker
        worker.start()

    # -- error --

    def _on_worker_error(self, msg: str):
        self._set_busy(False)
        self.status_bar.showMessage("Erreur")
        QMessageBox.critical(self, "Erreur", msg)


def _load_dotenv():
    """Load .env file into os.environ if it exists (no extra dependency)."""
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.is_file():
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("\"'")
            if key and key not in os.environ:
                os.environ[key] = value


def main():
    _load_dotenv()
    app = QApplication(sys.argv)
    app.setStyleSheet("""
        /* ── Global ── */
        QMainWindow {
            background-color: #f5f7fa;
        }
        QWidget {
            font-family: "SF Pro Text", "Helvetica Neue", "Segoe UI", sans-serif;
        }

        /* ── Inputs ── */
        QLineEdit, QSpinBox, QComboBox {
            font-size: 14px;
            padding: 8px 12px;
            border: 1px solid #d0d5dd;
            border-radius: 8px;
            background-color: #ffffff;
            color: #1d2939;
            selection-background-color: #528bff;
        }
        QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
            border: 2px solid #528bff;
            padding: 7px 11px;
        }
        QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
            background-color: #f2f4f7;
            color: #98a2b3;
        }
        QComboBox::drop-down {
            border: none;
            padding-right: 8px;
        }

        /* ── Labels ── */
        QLabel {
            font-size: 14px;
            color: #344054;
        }

        /* ── Group Box ── */
        QGroupBox {
            font-size: 15px;
            font-weight: 600;
            color: #1d2939;
            border: 1px solid #e4e7ec;
            border-radius: 12px;
            margin-top: 16px;
            padding: 20px 16px 12px 16px;
            background-color: #ffffff;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            subcontrol-position: top left;
            padding: 4px 12px;
            background-color: #528bff;
            color: #ffffff;
            border-radius: 6px;
            left: 12px;
        }

        /* ── Buttons ── */
        QPushButton {
            font-size: 14px;
            font-weight: 500;
            padding: 8px 20px;
            border: 1px solid #d0d5dd;
            border-radius: 8px;
            background-color: #ffffff;
            color: #344054;
        }
        QPushButton:hover {
            background-color: #f9fafb;
            border-color: #98a2b3;
        }
        QPushButton:pressed {
            background-color: #f2f4f7;
        }
        QPushButton:disabled {
            background-color: #f9fafb;
            color: #d0d5dd;
            border-color: #e4e7ec;
        }

        /* ── Checkboxes ── */
        QCheckBox {
            font-size: 14px;
            color: #344054;
            spacing: 8px;
        }
        QCheckBox::indicator {
            width: 18px;
            height: 18px;
            border: 2px solid #d0d5dd;
            border-radius: 4px;
            background-color: #ffffff;
        }
        QCheckBox::indicator:checked {
            background-color: #528bff;
            border-color: #528bff;
        }
        QCheckBox::indicator:hover {
            border-color: #528bff;
        }

        /* ── Table ── */
        QTableWidget {
            border: 1px solid #e4e7ec;
            border-radius: 8px;
            background-color: #ffffff;
            gridline-color: #f2f4f7;
            selection-background-color: #eff4ff;
            selection-color: #1d2939;
            font-size: 13px;
        }
        QTableWidget::item {
            padding: 6px 10px;
            border-bottom: 1px solid #f2f4f7;
        }
        QTableWidget::item:alternate {
            background-color: #f9fafb;
        }
        QHeaderView::section {
            background-color: #f9fafb;
            color: #475467;
            font-size: 13px;
            font-weight: 600;
            padding: 8px 10px;
            border: none;
            border-bottom: 2px solid #e4e7ec;
        }

        /* ── Log output ── */
        QTextEdit#logOutput {
            background-color: #1e2433;
            color: #e0e6f0;
            border: 1px solid #e4e7ec;
            border-radius: 8px;
            padding: 8px;
            font-size: 12px;
        }

        /* ── Detail panel ── */
        QTextEdit#detailText {
            background-color: #ffffff;
            color: #1d2939;
            border: 1px solid #e4e7ec;
            border-radius: 8px;
            padding: 8px;
        }

        /* ── Splitter ── */
        QSplitter::handle {
            background-color: #e4e7ec;
        }
        QSplitter::handle:horizontal {
            width: 3px;
            margin: 4px 2px;
            border-radius: 1px;
        }
        QSplitter::handle:vertical {
            height: 3px;
            margin: 2px 4px;
            border-radius: 1px;
        }
        QSplitter::handle:hover {
            background-color: #528bff;
        }

        /* ── Status bar ── */
        QStatusBar {
            background-color: #ffffff;
            color: #667085;
            border-top: 1px solid #e4e7ec;
            font-size: 13px;
            padding: 4px 8px;
        }

        /* ── Spin box buttons ── */
        QSpinBox::up-button, QSpinBox::down-button {
            border: none;
            width: 20px;
        }
    """)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
