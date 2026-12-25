# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Dante Ferraz Oliveira Paiva (MonoTech)
# Additional Terms (Section 7): see NOTICE and LICENSE in the repository root.
# -*- coding: utf-8 -*-
"""
DA-V Troubleshooting & Logs View
Diagnostics console, local loopback tests, firewall status checker and script triggers.
"""

import html
import os
import time
from typing import Dict, Optional

from src.ui.qt_compat import (
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    Qt,
    Signal,
)
from src.ui.theme import Theme

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class TroubleshootView(QWidget):
    """View dedicated to diagnostic actions, firewall verification, and structured logging."""
    loopback_requested = Signal()
    fix_firewall_requested = Signal()
    check_firewall_requested = Signal()
    export_logs_requested = Signal()
    check_update_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(Theme.SPACE_MD, Theme.SPACE_MD, Theme.SPACE_MD, Theme.SPACE_MD)
        layout.setSpacing(Theme.SPACE_MD)

        # ── Sub-navegacao: Log de Sessao | Auditoria (JSONL) | Registro de Funcoes ──
        nav_row = QHBoxLayout()
        nav_row.setSpacing(Theme.SPACE_SM)
        self._sub_buttons = []
        for idx, title in enumerate(("Log de Sessao", "Auditoria (JSONL)", "Registro de Funcoes")):
            btn = QPushButton(title)
            btn.setCheckable(True)
            btn.setMinimumWidth(0)
            btn.setObjectName("secondaryBtn")
            btn.clicked.connect(lambda _chk=False, i=idx: self.set_subview(i))
            nav_row.addWidget(btn, stretch=1)
            self._sub_buttons.append(btn)
        layout.addLayout(nav_row)

        self.sub_stack = QStackedWidget(self)
        layout.addWidget(self.sub_stack, stretch=1)

        # Subview 0: Log de Sessao + diagnosticos
        log_page = QWidget(self.sub_stack)
        log_lay = QVBoxLayout(log_page)
        log_lay.setContentsMargins(0, 0, 0, 0)
        log_lay.setSpacing(Theme.SPACE_MD)

        # ── Action Buttons (grade 3x2 para caber sem corte na folha) ──
        btn_grid = QGridLayout()
        btn_grid.setSpacing(Theme.SPACE_SM)
        btn_grid.setColumnStretch(0, 1)
        btn_grid.setColumnStretch(1, 1)
        btn_grid.setColumnStretch(2, 1)

        btn_loopback = QPushButton("Testar Loopback Local")
        btn_loopback.setMinimumWidth(0)
        btn_loopback.setObjectName("secondaryBtn")
        btn_loopback.clicked.connect(self.loopback_requested.emit)
        btn_grid.addWidget(btn_loopback, 0, 0)

        btn_firewall = QPushButton("Liberar Portas Firewall")
        btn_firewall.setMinimumWidth(0)
        btn_firewall.setToolTip("Libera UDP 9000-9020 e Beacon 9005 no firewall")
        btn_firewall.setObjectName("secondaryBtn")
        btn_firewall.clicked.connect(self.fix_firewall_requested.emit)
        btn_grid.addWidget(btn_firewall, 0, 1)

        btn_check_fw = QPushButton("Verificar Firewall")
        btn_check_fw.setMinimumWidth(0)
        btn_check_fw.setObjectName("secondaryBtn")
        btn_check_fw.clicked.connect(self.check_firewall_requested.emit)
        btn_grid.addWidget(btn_check_fw, 0, 2)

        btn_clear_log = QPushButton("Limpar Console")
        btn_clear_log.setMinimumWidth(0)
        btn_clear_log.setObjectName("secondaryBtn")
        btn_clear_log.clicked.connect(lambda: self.txt_logs.clear())
        btn_grid.addWidget(btn_clear_log, 1, 0)

        btn_export_zip = QPushButton("Exportar Diagnóstico (.zip)")
        btn_export_zip.setMinimumWidth(0)
        btn_export_zip.setObjectName("secondaryBtn")
        btn_export_zip.setToolTip("Gera pacote compactado YYYY-MM-DD_HH-MM-SS_DA-V-log.zip com logs e telemetria")
        btn_export_zip.clicked.connect(self.export_logs_requested.emit)
        btn_grid.addWidget(btn_export_zip, 1, 1)

        btn_check_update = QPushButton("Buscar Atualizações")
        btn_check_update.setMinimumWidth(0)
        btn_check_update.setObjectName("secondaryBtn")
        btn_check_update.setToolTip("Verifica se há novas versões do DA-V disponíveis")
        btn_check_update.clicked.connect(self.check_update_requested.emit)
        btn_grid.addWidget(btn_check_update, 1, 2)

        log_lay.addLayout(btn_grid)

        # ── Formatted Log Terminal ──
        self.txt_logs = QTextEdit()
        self.txt_logs.setReadOnly(True)
        self.txt_logs.setMinimumHeight(220)
        log_lay.addWidget(self.txt_logs, stretch=1)
        self.sub_stack.addWidget(log_page)

        # Subview 1: Auditoria de Seguranca (JSONL)
        audit_page = QWidget(self.sub_stack)
        audit_lay = QVBoxLayout(audit_page)
        audit_lay.setContentsMargins(0, 0, 0, 0)
        audit_lay.setSpacing(Theme.SPACE_SM)

        audit_bar = QHBoxLayout()
        self.lbl_audit_summary = QLabel("Trilha de Auditoria Anti-RAT / Acesso Remoto (JSONL)")
        self.lbl_audit_summary.setStyleSheet("color: #cbd5e1; font-weight: 600;")
        audit_bar.addWidget(self.lbl_audit_summary, stretch=1)
        btn_refresh_audit = QPushButton("Atualizar Auditoria")
        btn_refresh_audit.setObjectName("secondaryBtn")
        btn_refresh_audit.clicked.connect(self.refresh_audit_log)
        audit_bar.addWidget(btn_refresh_audit)
        audit_lay.addLayout(audit_bar)

        self.tbl_audit = QTableWidget(0, 4, audit_page)
        self.tbl_audit.setHorizontalHeaderLabels(["Data/Hora", "Evento", "Peer", "Detalhes"])
        self.tbl_audit.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_audit.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_audit.verticalHeader().setVisible(False)
        audit_hdr = self.tbl_audit.horizontalHeader()
        audit_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        audit_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        audit_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        audit_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        audit_lay.addWidget(self.tbl_audit, stretch=1)
        self.sub_stack.addWidget(audit_page)

        # Subview 2: Registro de Funcoes e Prontidao de Plataforma
        reg_page = QWidget(self.sub_stack)
        reg_lay = QVBoxLayout(reg_page)
        reg_lay.setContentsMargins(0, 0, 0, 0)
        reg_lay.setSpacing(Theme.SPACE_SM)

        reg_bar = QHBoxLayout()
        self.lbl_registry_summary = QLabel("Registro de Funcoes e Modulos DA-V")
        self.lbl_registry_summary.setWordWrap(True)
        self.lbl_registry_summary.setStyleSheet("color: #cbd5e1; font-weight: 600;")
        reg_bar.addWidget(self.lbl_registry_summary, stretch=1)
        btn_refresh_reg = QPushButton("Atualizar Registro")
        btn_refresh_reg.setObjectName("secondaryBtn")
        btn_refresh_reg.clicked.connect(lambda: self.refresh_function_registry())
        reg_bar.addWidget(btn_refresh_reg)
        reg_lay.addLayout(reg_bar)

        self.tbl_registry = QTableWidget(0, 4, reg_page)
        self.tbl_registry.setHorizontalHeaderLabels(["Funcao / Recurso", "Categoria", "Estado", "Escopo"])
        self.tbl_registry.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_registry.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_registry.verticalHeader().setVisible(False)
        reg_hdr = self.tbl_registry.horizontalHeader()
        reg_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        reg_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        reg_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        reg_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        reg_lay.addWidget(self.tbl_registry, stretch=1)
        self.sub_stack.addWidget(reg_page)

        self.set_subview(0)
        self.refresh_audit_log()
        self.refresh_function_registry()

    def set_subview(self, index: int) -> None:
        idx = max(0, min(int(index), len(self._sub_buttons) - 1))
        self.sub_stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._sub_buttons):
            btn.blockSignals(True)
            btn.setChecked(i == idx)
            btn.blockSignals(False)
        if idx == 1:
            self.refresh_audit_log()
        elif idx == 2:
            self.refresh_function_registry()

    def refresh_audit_log(self, limit: int = 200) -> None:
        try:
            from src.dav.modules.remote_desktop.security_gate import SecurityAuditLog
            rows = SecurityAuditLog.read_recent(limit=limit)
        except Exception:
            rows = []
        self.tbl_audit.setRowCount(0)
        for r_idx, entry in enumerate(reversed(rows)):
            self.tbl_audit.insertRow(r_idx)
            ts = str(entry.get("ts_utc") or entry.get("ts") or "")
            if not ts and entry.get("ts_unix"):
                ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(entry["ts_unix"])))
            evt = str(entry.get("event") or "")
            det_obj = entry.get("details") if isinstance(entry.get("details"), dict) else entry
            peer = str(
                det_obj.get("peer")
                or det_obj.get("peer_id")
                or det_obj.get("ip")
                or entry.get("peer")
                or ""
            )
            detail_parts = []
            for k, v in det_obj.items():
                if k not in ("peer", "peer_id") and v not in ("", None):
                    detail_parts.append(f"{k}={v}")
            detail = " | ".join(detail_parts) if detail_parts else str(entry.get("summary") or "")
            for c_idx, val in enumerate((ts, evt, peer, detail)):
                self.tbl_audit.setItem(r_idx, c_idx, QTableWidgetItem(val))
        self.lbl_audit_summary.setText(f"Auditoria de Seguranca (JSONL): {len(rows)} evento(s) recente(s)")

    def refresh_function_registry(
        self,
        registry: Optional[object] = None,
        active_perms: Optional[Dict[str, bool]] = None,
    ) -> None:
        if registry is not None:
            self._cached_registry = registry
        if active_perms is not None:
            self._cached_active_perms = dict(active_perms)
        try:
            from src.dav.modules.remote_desktop.function_registry import FunctionRegistry
            reg = getattr(self, "_cached_registry", None) or FunctionRegistry()
            snap = reg.get_snapshot(active_perms=getattr(self, "_cached_active_perms", None))
        except Exception:
            snap = {"platform": {}, "unattended": {}, "functions": [], "modules": []}

        plat = snap.get("platform") or {}
        unatt = snap.get("unattended") or {}
        host_id = unatt.get("host_id") or "----"
        os_name = plat.get("os", "")
        if os_name == "windows":
            gp = str(plat.get("gamepad_driver") or ("ViGEmBus OK" if plat.get("gamepad_ready") else "ViGEmBus Pendente"))
            fw = str(plat.get("firewall") or "")
            env_desc = f"Windows ({plat.get('display_backend', 'WGC')}) | {gp}" + (f" | {fw}" if fw else "")
        else:
            env_desc = (
                f"{plat.get('distro', 'linux')} ({plat.get('display_backend', 'desktop')}) | "
                f"{plat.get('gamepad_driver', '/dev/uinput')} | "
                f"Wayland token: {'OK' if plat.get('wayland_restore_saved') else 'Pendente'}"
            )
        self.lbl_registry_summary.setText(
            f"Host ID: {host_id} | Nao Supervisionado: {'Ativo' if unatt.get('enabled') else 'Desativado'} | {env_desc}"
        )

        funcs = snap.get("functions") or []
        self.tbl_registry.setRowCount(0)
        for r_idx, item in enumerate(funcs):
            self.tbl_registry.insertRow(r_idx)
            title_txt = str(item.get("title") or item.get("name") or item.get("key") or "")
            cat_txt = str(item.get("category") or "")
            state_txt = str(item.get("status") or item.get("status_label") or item.get("state") or "")
            sum_txt = str(item.get("summary") or item.get("scope_note") or "")
            req_txt = str(item.get("requirement") or "")
            scope_txt = f"{sum_txt} ({req_txt})" if (sum_txt and req_txt) else (sum_txt or req_txt)
            for c_idx, val in enumerate((title_txt, cat_txt, state_txt, scope_txt)):
                self.tbl_registry.setItem(r_idx, c_idx, QTableWidgetItem(val))

    def append_log(self, level: str, text: str):
        color = "#7dd3fc" if level == "INFO" else ("#fcd34d" if level == "WARN" else ("#fca5a5" if level == "ERROR" else "#86efac"))
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        safe_text = html.escape(str(text))
        self.txt_logs.append(
            f"<span style='color:#9ccfd8;'>[{ts[11:]}]</span> "
            f"<span style='color:{color}; font-weight:bold;'>[{level}]</span> "
            f"<span style='color:#f2fbfb;'>{safe_text}</span>"
        )
        try:
            import sys
            if getattr(sys, "frozen", False):
                if sys.platform == "win32":
                    base_log = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "DA-V")
                else:
                    base_log = os.path.join(os.path.expanduser("~"), ".local", "state", "dav")
                log_dir = os.path.join(base_log, "logs")
            else:
                log_dir = os.path.join(_PROJECT_ROOT, "logs")
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, "dav_transmission.log"), "a", encoding="utf-8") as f:
                f.write(f"[{ts}] [{level}] {text}\n")
        except Exception:
            pass
