"""Small settings dialog for the desktop companion."""

from __future__ import annotations

import copy
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
)


class SettingsDialog(QDialog):
    def __init__(self, cfg: dict[str, Any], parent=None) -> None:
        super().__init__(parent)
        self.cfg = copy.deepcopy(cfg)
        self.setWindowTitle("Agent Pulse 设置")
        self.setMinimumWidth(360)

        root = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(8)
        window = self.cfg["window"]
        dsh = self.cfg["dsh"]
        temp = self.cfg["temperature"]
        relay = self.cfg.get("relay", {})
        usage = self.cfg.get("usage", {})

        self.theme = QComboBox()
        self.theme.addItem("深色", "dark")
        self.theme.addItem("浅色", "light")
        self.theme.setCurrentIndex(0 if window.get("theme", "dark") == "dark" else 1)
        form.addRow("主题", self.theme)

        self.refresh = QSpinBox()
        self.refresh.setRange(500, 5000)
        self.refresh.setSingleStep(100)
        self.refresh.setSuffix(" ms")
        self.refresh.setValue(int(window.get("refresh_ms", 500)))
        form.addRow("刷新间隔", self.refresh)

        self.opacity = QDoubleSpinBox()
        self.opacity.setRange(0.5, 1.0)
        self.opacity.setSingleStep(0.02)
        self.opacity.setDecimals(2)
        self.opacity.setValue(float(window.get("opacity", 0.92)))
        form.addRow("不透明度", self.opacity)

        self.always_on_top = QCheckBox("始终置顶")
        self.always_on_top.setChecked(bool(window.get("always_on_top", True)))
        form.addRow("", self.always_on_top)

        self.hide_offline = QCheckBox("隐藏未运行的 Agent")
        self.hide_offline.setChecked(bool(window.get("hide_offline_agents", False)))
        form.addRow("", self.hide_offline)

        self.temp_mode = QComboBox()
        for label, value in (
            ("自动（HWiNFO → LHM → ACPI）", "auto"),
            ("HWiNFO 共享内存", "hwinfo"),
            ("LibreHardwareMonitor WMI", "lhm"),
            ("ACPI 温区", "acpi"),
            ("关闭", "off"),
        ):
            self.temp_mode.addItem(label, value)
        index = self.temp_mode.findData(str(temp.get("mode", "auto")))
        self.temp_mode.setCurrentIndex(max(0, index))
        form.addRow("温度来源", self.temp_mode)

        self.auto_hwinfo = QCheckBox("随悬浮窗启动 HWiNFO（会请求管理员权限）")
        self.auto_hwinfo.setChecked(bool(temp.get("auto_start_hwinfo", True)))
        form.addRow("", self.auto_hwinfo)

        self.hwinfo_path = QLineEdit(str(temp.get("hwinfo_path", "") or ""))
        self.hwinfo_path.setPlaceholderText(r"C:\Program Files\HWiNFO64\HWiNFO64.exe")
        form.addRow("HWiNFO 路径", self.hwinfo_path)

        self.billing_source = QComboBox()
        self.billing_source.addItem("DSH 账号（本地登录态）", "dsh-account")
        self.billing_source.addItem("只做 token 折算", "none")
        index = self.billing_source.findData(str(dsh.get("billing_source", "dsh-account")))
        self.billing_source.setCurrentIndex(max(0, index))
        form.addRow("用量来源", self.billing_source)

        self.mask_titles = QCheckBox("任务名脱敏（Task 1/2/3）")
        self.mask_titles.setChecked(bool(dsh.get("mask_task_titles", True)))
        form.addRow("", self.mask_titles)

        self.show_relay = QCheckBox("显示中转站")
        self.show_relay.setChecked(bool(relay.get("enabled", False)))
        form.addRow("", self.show_relay)

        self.relay_label = QLineEdit(str(relay.get("label", "Relay") or "Relay"))
        form.addRow("中转站名称", self.relay_label)

        self.relay_base_url = QLineEdit(str(relay.get("base_url", "") or ""))
        self.relay_base_url.setPlaceholderText("https://your-relay.example.com/api/v1")
        form.addRow("中转站 Base URL", self.relay_base_url)

        self.relay_credential = QLineEdit(str(relay.get("credential_target", "") or ""))
        self.relay_credential.setPlaceholderText("Windows 凭据目标，例如 AgentPulse:relay")
        form.addRow("Windows 凭据目标", self.relay_credential)

        self.rotation = QSpinBox()
        self.rotation.setRange(3, 60)
        self.rotation.setSuffix(" 秒")
        self.rotation.setValue(max(3, min(60, int(usage.get("rotation_ms", 10000)) // 1000)))
        form.addRow("用量轮播间隔", self.rotation)

        root.addLayout(form)
        note = QLabel("配置保存在 %APPDATA%\\AgentPulse\\config.json；不包含任何 API Key 或中转站地址。")
        note.setWordWrap(True)
        note.setStyleSheet("color: #94a3b8; font-size: 10px;")
        root.addWidget(note)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def accept(self) -> None:
        self.cfg["window"]["theme"] = self.theme.currentData()
        self.cfg["window"]["refresh_ms"] = int(self.refresh.value())
        self.cfg["window"]["opacity"] = float(self.opacity.value())
        self.cfg["window"]["always_on_top"] = bool(self.always_on_top.isChecked())
        self.cfg["window"]["hide_offline_agents"] = bool(self.hide_offline.isChecked())
        self.cfg["temperature"]["mode"] = self.temp_mode.currentData()
        self.cfg["temperature"]["auto_start_hwinfo"] = bool(self.auto_hwinfo.isChecked())
        self.cfg["temperature"]["hwinfo_path"] = self.hwinfo_path.text().strip()
        self.cfg["dsh"]["billing_source"] = self.billing_source.currentData()
        self.cfg["dsh"]["mask_task_titles"] = bool(self.mask_titles.isChecked())
        self.cfg.setdefault("relay", {})
        self.cfg["relay"]["enabled"] = bool(self.show_relay.isChecked())
        self.cfg["relay"]["label"] = self.relay_label.text().strip() or "Relay"
        self.cfg["relay"]["base_url"] = self.relay_base_url.text().strip()
        self.cfg["relay"]["credential_target"] = self.relay_credential.text().strip()
        self.cfg.setdefault("usage", {})
        self.cfg["usage"]["rotation_ms"] = int(self.rotation.value()) * 1000
        super().accept()

    def get_config(self) -> dict[str, Any]:
        return self.cfg
