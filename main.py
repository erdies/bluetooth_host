#!/usr/bin/env python3
import sys
import asyncio
import contextlib

from PyQt6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QTextEdit,
    QLineEdit,
    QPushButton,
    QDialog,
    QDialogButtonBox,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
)
from PyQt6.QtGui import QAction, QKeySequence, QIcon
from PyQt6.QtCore import Qt

from bleak import BleakClient, BleakScanner, BleakError
from qasync import QEventLoop

# ==== Bluetooth-Konfiguration ================================================

SERVICE_UUID = "12345678-1234-1234-1234-1234567890ab"
CHAR_UUID    = "abcdefab-1234-5678-1234-abcdefabcdef"

# Start-Default, wird später über den Scan-Dialog geändert
TARGET_NAME = "ESP32C3-OLED"

HEARTBEAT_SEC = 2.0
SCAN_TIMEOUT  = 8.0

def make_dc_callback(ev: asyncio.Event):
    """Callback, der bei Disconnect das Event setzt."""
    loop = asyncio.get_event_loop()

    def _cb(_client):
        loop.call_soon_threadsafe(ev.set)

    return _cb


async def find_device(log, target_name: str):
    """
    Suche nach Gerät mit passender SERVICE_UUID und (optional) TARGET_NAME.

    Wenn target_name leer ist, wird nur die UUID geprüft, der Name ist egal.
    """
    target_name = (target_name or "").strip()

    while True:
        if target_name:
            log(f"Scanne nach Bluetooth-Geräten mit UUID {SERVICE_UUID} und Name {target_name} …")
        else:
            log(f"Scanne nach Bluetooth-Geräten mit UUID {SERVICE_UUID} (Name egal) …")

        devices = await BleakScanner.discover(return_adv=True, timeout=SCAN_TIMEOUT)

        for dev, adv in devices.values():
            uuids = set((adv.service_uuids or []))
            uuids_lower = {u.lower() for u in uuids}
            name = (adv.local_name or dev.name or "").strip()

            name_match = (not target_name) or (name == target_name)

            if (
                SERVICE_UUID.lower() in uuids_lower
                and name_match
            ):
                log(f"Zielgerät gefunden: {dev.address} ({name})")
                return dev

        log("Kein passendes Gerät gefunden. Neuer Versuch …")
        await asyncio.sleep(2.0)


async def heartbeat(client: BleakClient, dc_event: asyncio.Event):
    """Leichter Periodic-Check, der Disconnects früh erkennt."""
    try:
        while not dc_event.is_set():
            await asyncio.sleep(HEARTBEAT_SEC)
            try:
                _ = client.services  # triggert Discovery/prüft Verbindung
                if not client.is_connected:
                    dc_event.set()
            except Exception:
                dc_event.set()
                break
    except asyncio.CancelledError:
        # Task wird beim Reconnect bewusst gecancelt → kein Fehler
        return


# ==== Scan-Dialog ============================================================

class ScanDialog(QDialog):
    def __init__(self, devices, parent=None):
        """
        devices: Liste von Dicts:
            {"name": str, "address": str, "uuids": list[str]}
        """
        super().__init__(parent)
        self.setWindowTitle("Gefundene Geräte")
        self.resize(400, 300)

        layout = QVBoxLayout(self)

        self.list_widget = QListWidget()
        for dev in devices:
            name = dev["name"] or "(ohne Namen)"
            text = f"{name}  [{dev['address']}]"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, dev)
            self.list_widget.addItem(item)

        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)

        layout.addWidget(self.list_widget)

        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    @property
    def selected_device(self):
        item = self.list_widget.currentItem()
        if not item:
            return None
        return item.data(Qt.ItemDataRole.UserRole)


# ==== GUI-Klasse =============================================================

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()

        self.setWindowTitle("Bluetooth: ESP32C3-OLED")
        self.setWindowIcon(QIcon("icons/microchip.png"))
        self.resize(800, 600)
        # Async-Queue für Texteingaben (GUI → Bluetooth-Loop)
        self.line_queue: asyncio.Queue = asyncio.Queue()
        # Referenz auf laufende Bluetooth-Task
        self.bt_task: asyncio.Task | None = None
        # Referenz auf aktuellen BleakClient für sauberes Disconnect
        self.ble_client: BleakClient | None = None
        self._build_ui()
        self._build_menu()
        # Initialer Status: nicht verbunden
        self.set_status(f"Bereit – TARGET_NAME = {TARGET_NAME}, nicht verbunden")

    # ---------------- UI -----------------------------------------------------

    def _build_ui(self):
        central = QWidget(self)
        vbox = QVBoxLayout(central)

        # Log-Ausgabe
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        vbox.addWidget(self.log_view)

        # Eingabefeld + Senden-Button
        hbox = QHBoxLayout()
        self.input_line = QLineEdit()
        self.input_line.setPlaceholderText(
            "Text eingeben und ENTER oder 'Senden' drücken …"
        )
        self.send_button = QPushButton("Senden")

        hbox.addWidget(self.input_line)
        hbox.addWidget(self.send_button)
        vbox.addLayout(hbox)

        self.setCentralWidget(central)

        # Signals
        self.send_button.clicked.connect(self.on_send_clicked)
        self.input_line.returnPressed.connect(self.on_send_clicked)

    def _build_menu(self):
        menu_bar = self.menuBar()
        file_menu = menu_bar.addMenu("Datei")

        # Connect
        connect_action = QAction("Connect", self)
        connect_action.triggered.connect(self.on_connect)
        file_menu.addAction(connect_action)

        # Scan
        scan_action = QAction("Scan", self)
        scan_action.triggered.connect(self.on_scan)
        file_menu.addAction(scan_action)

        # Exit
        exit_action = QAction("Exit", self)
        exit_action.setShortcut(QKeySequence.StandardKey.Quit)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

    # ---------------- Hilfsfunktionen ----------------------------------------

    def log(self, text: str):
        """Text im Log-Fenster anzeigen (nicht in der Statusleiste)."""
        self.log_view.append(text)

    def set_status(self, text: str, timeout_ms: int = 0):
        """Nur für echte Statusmeldungen (Verbinde/Verbunden/Nicht verbunden)."""
        self.statusBar().showMessage(text, timeout_ms)

    # ---------------- Slots ---------------------------------------------------

    def on_send_clicked(self):
        msg = self.input_line.text()
        if not msg:
            return
        self.input_line.clear()
        self.log(f"Du: {msg}")
        loop = asyncio.get_event_loop()
        # Nachricht asynchron in die Queue stellen
        loop.create_task(self.line_queue.put(msg))

    def on_connect(self):
        """Menüpunkt 'Connect' – Bluetooth-Loop starten (falls noch nicht läuft)."""
        if self.bt_task is not None and not self.bt_task.done():
            self.log("Bluetooth ist bereits aktiv.")
            return

        loop = asyncio.get_event_loop()
        self.bt_task = loop.create_task(main_bt(self))
        self.log("Starte Bluetooth-Verbindung …")
        self.set_status("Verbinde …")

    def on_scan(self):
        """Menüpunkt 'Scan' – laufende Verbindung stoppen, dann Scan durchführen."""
        loop = asyncio.get_event_loop()
        loop.create_task(self._scan_for_devices())

    async def _scan_for_devices(self):
        # Falls Bluetooth gerade aktiv ist, stoppen und sauber trennen,
        # da gleich ein eigener Scan läuft.
        if self.bt_task is not None and not self.bt_task.done():
            self.log("Stoppe laufende Bluetooth-Verbindung für Scan …")
            self.bt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.bt_task
            self.bt_task = None

            # WICHTIG: neue Queue, damit keine alten Wartetasks mehr
            # Nachrichten wegfressen können.
            self.line_queue = asyncio.Queue()

        await self._disconnect_ble()

        self.log(f"Scanne nach Geräten mit Service-UUID {SERVICE_UUID} …")

        try:
            devices = await BleakScanner.discover(return_adv=True, timeout=SCAN_TIMEOUT)
        except Exception as e:
            self.log(f"Scan fehlgeschlagen: {e}")
            QMessageBox.warning(self, "Scan", f"Scan fehlgeschlagen:\n{e}")
            return

        matches = []
        for dev, adv in devices.values():
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            if SERVICE_UUID.lower() not in uuids:
                continue

            name = (adv.local_name or dev.name or "").strip()
            matches.append({
                "name": name,
                "address": dev.address,
                "uuids": uuids,
            })

        if not matches:
            QMessageBox.information(
                self,
                "Scan",
                "Kein Gerät mit passender Service-UUID gefunden."
            )
            return

        dlg = ScanDialog(matches, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dev = dlg.selected_device
            if dev is not None:
                global TARGET_NAME
                TARGET_NAME = dev["name"]
                self.log(f"Neuer Standard-TARGET_NAME: {TARGET_NAME}")
                self.setWindowTitle(f"Bluetooth: {TARGET_NAME}")
                # Keine Statusleiste, weil keine echte Verbindungsstatus-Meldung
                self.on_connect()

    async def _disconnect_ble(self):
        """Sauberes Disconnect des BleakClient beim Beenden oder vor Scan."""
        client = self.ble_client
        if client is not None and client.is_connected:
            self.log("Trenne Bluetooth-Verbindung …")
            with contextlib.suppress(Exception):
                await client.disconnect()
        self.ble_client = None
        self.set_status("Nicht verbunden")

    def closeEvent(self, event):
        """Beim Schließen Bluetooth-Task abbrechen und explizit disconnecten."""
        # Bluetooth-Hauptloop beenden
        if self.bt_task is not None and not self.bt_task.done():
            self.bt_task.cancel()

        # Explizit Disconnect schedulen, falls es noch einen Client gibt
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = None

        if loop is not None:
            loop.create_task(self._disconnect_ble())

        super().closeEvent(event)


# ==== Angepasster Bluetooth-Loop für die GUI =================================

async def run_once(window: MainWindow):
    """Eine komplette Connect-Session (inkl. Reconnect-Trigger bei Disconnect)."""
    dev = await find_device(window.log, TARGET_NAME)
    dc_event = asyncio.Event()
    dc_cb = make_dc_callback(dc_event)

    # Client explizit erzeugen und im Fenster merken
    client = BleakClient(dev, timeout=15.0, disconnected_callback=dc_cb)
    window.ble_client = client

    msg = f"Verbinde mit: {dev.address} ({dev.name})"
    window.log(msg)
    window.set_status(msg)

    try:
        async with client:
            if not client.is_connected:
                raise BleakError("Verbindung fehlgeschlagen.")

            _ = client.services  # Service-Discovery

            # Verbindungsstatus "connected"
            window.set_status(f"Verbunden mit: {dev.address} ({dev.name})")

            hb = asyncio.create_task(heartbeat(client, dc_event))
            line_q = window.line_queue

            window.log("Verbunden. Tippe Text und drücke ENTER.")

            try:
                while True:
                    wait_dc = asyncio.create_task(dc_event.wait())
                    wait_line = asyncio.create_task(line_q.get())
                    done, pending = await asyncio.wait(
                        {wait_dc, wait_line},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()

                    # Disconnect erkannt → Loop verlassen, damit Reconnect passieren kann
                    if wait_dc in done and wait_dc.result() is True:
                        window.log("Verbindung verloren, versuche neu zu verbinden …")
                        break

                    # Eingabe aus GUI
                    if wait_line in done:
                        msg = wait_line.result()
                        if msg is None:
                            # In dieser Variante ungenutzt, könnte aber als EOF dienen
                            return
                        msg = msg.rstrip("\r\n")

                        try:
                            _ = client.services
                            await client.write_gatt_char(
                                CHAR_UUID,
                                msg.encode("utf-8"),
                                response=False,
                            )
                            window.log(f"Gesendet: {msg}")
                        except Exception as e:
                            window.log(f"Schreibfehler: {e}")
                            break
            finally:
                hb.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb
    finally:
        window.log("Verbindung geschlossen.")
        # Verbindungsstatus "not connected"
        window.set_status("Nicht verbunden")
        # Referenz zurücksetzen – zur Sicherheit
        window.ble_client = None


async def main_bt(window: MainWindow):
    """Endlosschleife mit automatischem Reconnect (angepasst an GUI)."""
    window.log("Bluetooth-Hauptloop gestartet.")
    try:
        while True:
            try:
                await run_once(window)
            except (BleakError, OSError) as e:
                window.log(f"Verbindungsfehler: {e}")
                window.set_status("Nicht verbunden (Verbindungsfehler)")
            await asyncio.sleep(1.0)
    except asyncio.CancelledError:
        window.log("Bluetooth-Hauptloop abgebrochen.")
        window.set_status("Nicht verbunden")
        raise


# ==== Programmstart mit qasync ===============================================

def main():
    app = QApplication(sys.argv)

    # qasync-Eventloop mit Qt verknüpfen
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    window = MainWindow()
    window.show()

    with loop:
        loop.run_forever()


if __name__ == "__main__":
    main()
