#!/usr/bin/env python3
"""
GSM Modem Manager - Main entry point.
"""
##import faulthandler
import sys
from pathlib import Path
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QTimer
from gui.main_window import MainWindow

def main():
    ##faulthandler.enable()
    app = QApplication(sys.argv)
    
    # Load stylesheet
    bundle_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    with open(bundle_dir / "resources" / "style.qss", "r", encoding="utf-8") as f:
        app.setStyleSheet(f.read())
    
    window = MainWindow()
    window.show()
    if "--smoke-test" in sys.argv:
        QTimer.singleShot(1000, app.quit)
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
