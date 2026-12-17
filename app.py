#!/usr/bin/env python3
# UART Monitor — дашборд: график, гистограмма, карточки статистики,
# журнал аварий и отчётность с ограничением роста.
# TEST_MODE = True — демо-генератор; False — реальный порт.

import sys
import os
import csv
import glob
import random
import time as _time
from datetime import datetime
from collections import deque, defaultdict

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QFrame, QListWidget, QListWidgetItem,
)
import pyqtgraph as pg

# ---------------- НАСТРОЙКИ ----------------
TEST_MODE = True
PORT_NAME = "/dev/ttyUSB0"
BAUD_RATE = 9600
WINDOW_POINTS = 300
RANGE_MIN, RANGE_MAX = 1.0, 3.5
HIST_BINS = 20
HIST_LO, HIST_HI = 0.0, 4.0
ERROR_PREFIXES = ("ALARM", "ERR", "ERROR")

# --- Политика отчётности ---
REPORTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
RETENTION_DAYS = 30        # файлы старше этого срока удаляются при запуске
MAX_REPORTS_MB = 50        # суммарный лимит папки отчётов

# --- Анти-мигание плашки ---
BANNER_HOLD_ALARM = 4.0    # красная плашка живёт минимум 4 секунды
BANNER_HOLD_WARN = 2.0     # жёлтая — минимум 2 секунды
BANNER_HOLD_INFO = 4.0     # информационные сообщения (отчёт) — 4 секунды
# -------------------------------------------

ACCENT = "#00c896"
UI_ACCENT = "#7c6cf0"
GREEN, YELLOW, RED, GRAY = "#5cd67a", "#e8b944", "#e05050", "#9a9ab5"

BANNER_ALARM = ("background: #3a1a1f; color: #ff7a7a; border-radius: 8px;"
                "padding: 10px; font-weight: bold; font-size: 14px;")
BANNER_WARN = ("background: #3a3418; color: #e8b944; border-radius: 8px;"
               "padding: 10px; font-weight: bold; font-size: 14px;")
BANNER_INFO = ("background: #2a2a40; color: #c8c8d8; border-radius: 8px;"
               "padding: 10px; font-size: 13px;")
BANNER_OK = ("background: #1f3a2a; color: #9fe8b8; border-radius: 8px;"
             "padding: 10px; font-size: 13px;")

STYLE = """
QMainWindow, QWidget { background: #16161d; }
QLabel { color: #9a9ab5; font-size: 12px; }
#card { background: #1e1f28; border: 1px solid #2a2a40; border-radius: 10px; }
#cardTitle { color: #9a9ab5; font-size: 11px; }
#cardValue { color: #e8e8f2; font-size: 22px; font-weight: bold; }
#valueLabel { color: #e8e8f2; font-size: 44px; font-weight: bold; }
#statusLabel { font-size: 15px; font-weight: bold; color: #9a9ab5; }
#errorsTitle { color: #e8b944; font-size: 13px; font-weight: bold; }
QListWidget {
    background: #1e1f28; color: #d0d0d0; border: 1px solid #2a2a40;
    border-radius: 8px; font-size: 12px; padding: 4px;
}
QPushButton {
    background: #7c6cf0; color: white; border: none; border-radius: 8px;
    padding: 10px 22px; font-weight: bold; font-size: 14px;
}
QPushButton:hover { background: #948cf5; }
QComboBox {
    background: #26263a; color: #e8e8f2; border: 1px solid #3a3a55;
    border-radius: 8px; padding: 8px 12px; font-size: 13px;
}
#indicator { border-radius: 7px; }
"""


# ================= Политика отчётности =================

def cleanup_reports():
    """Удаляет отчёты старше RETENTION_DAYS, затем подрезает папку до лимита."""
    if not os.path.isdir(REPORTS_DIR):
        return
    cutoff = _time.time() - RETENTION_DAYS * 86400
    files = sorted(glob.glob(os.path.join(REPORTS_DIR, "session_*.csv")),
                   key=os.path.getmtime)
    for f in list(files):
        if os.path.getmtime(f) < cutoff:
            os.remove(f)
            files.remove(f)
    total = sum(os.path.getsize(f) for f in files)
    while total > MAX_REPORTS_MB * 1024 * 1024 and files:
        oldest = files.pop(0)
        total -= os.path.getsize(oldest)
        os.remove(oldest)


def reports_usage():
    """Возвращает (число файлов, суммарный объём в МБ)."""
    files = glob.glob(os.path.join(REPORTS_DIR, "session_*.csv"))
    return len(files), sum(os.path.getsize(f) for f in files) / 1024 / 1024


def save_session_report(raw, alarms_by_minute, started_at):
    """Сохраняет минутную свёртку сессии в CSV.
    raw — список (t, value); alarms_by_minute — {номер_минуты: количество}."""
    os.makedirs(REPORTS_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join(REPORTS_DIR, f"session_{stamp}.csv")
    by_min = defaultdict(list)
    for t, v in raw:
        by_min[int(t // 60)].append(v)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["отчёт по сессии начатой",
                    started_at.strftime("%Y-%m-%d %H:%M:%S")])
        w.writerow(["минута_сессии", "минимум", "максимум",
                    "среднее", "точек", "аварий"])
        for m in sorted(by_min):
            vs = by_min[m]
            w.writerow([f"{m:02d}:00", f"{min(vs):.3f}", f"{max(vs):.3f}",
                        f"{sum(vs)/len(vs):.3f}", len(vs),
                        alarms_by_minute.get(m, 0)])
    return path


# ================= Приложение =================

def read_from_port():
    """Возвращает ('data', float) | ('error', str) | None."""
    global _ser
    try:
        import serial
        if _ser is None:
            _ser = serial.Serial(PORT_NAME, BAUD_RATE, timeout=1)
        line = _ser.readline().decode("utf-8", errors="replace").strip()
        if not line:
            return None
        if any(line.upper().startswith(p) for p in ERROR_PREFIXES):
            return ("error", line)
        return ("data", float(line))
    except (ValueError, TypeError):
        return None
    except Exception:
        _ser = None
        return None


_ser = None


def make_card(title):
    box = QFrame(); box.setObjectName("card")
    lay = QVBoxLayout(box); lay.setContentsMargins(12, 8, 12, 8); lay.setSpacing(2)
    t = QLabel(title); t.setObjectName("cardTitle")
    v = QLabel("—"); v.setObjectName("cardValue")
    lay.addWidget(t); lay.addWidget(v)
    return box, v


class Monitor(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("UART Monitor")
        self.resize(1100, 660)
        self.setStyleSheet(STYLE)

        cleanup_reports()                    # политика: почистить при старте

        self.values = deque(maxlen=WINDOW_POINTS)   # для экрана
        self.raw = []                        # сырые точки сессии для отчёта
        self.alarms_by_minute = defaultdict(int)
        self.errors = deque(maxlen=100)
        self.running = False
        self.t = 0.0
        self.alarm_text = None               # текст активной аварии
        self.banner_hold = 0.0               # до этого времени плашку не гасим
        self._kind = None                    # ALARM / WARN / OK / INFO
        self.smooth = None
        self.session_start = datetime.now()

        # --- Левая панель ---
        self.value_label = QLabel("—")
        self.value_label.setObjectName("valueLabel")
        self.status_label = QLabel("Остановлено")
        self.status_label.setObjectName("statusLabel")
        card_min, self.c_min = make_card("МИНИМУМ")
        card_max, self.c_max = make_card("МАКСИМУМ")
        card_avg, self.c_avg = make_card("СРЕДНЕЕ")
        card_err, self.c_err = make_card("АВАРИЙ")
        self.reports_label = QLabel()
        self._update_reports_label()

        left = QVBoxLayout()
        left.addWidget(self.value_label)
        left.addWidget(QLabel("ед."))
        left.addSpacing(10)
        left.addWidget(self.status_label)
        left.addSpacing(14)
        for c in (card_min, card_max, card_avg, card_err):
            left.addWidget(c)
        left.addSpacing(10)
        left.addWidget(self.reports_label)
        left.addStretch(1)

        # --- График ---
        pg.setConfigOptions(background="#1e1f24", foreground="#d0d0d0")
        self.plot = pg.PlotWidget(title="Сигнал в реальном времени")
        self.plot.setLabel("left", "Значение")
        self.plot.setLabel("bottom", "с")
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.curve = self.plot.plot(pen=pg.mkPen(ACCENT, width=2))
        self.smooth_curve = self.plot.plot(
            pen=pg.mkPen("#7c6cf0", width=2, style=Qt.DashLine))
        self.lo_line = pg.InfiniteLine(pos=RANGE_MIN, angle=0,
                                       pen=pg.mkPen(YELLOW, style=Qt.DashLine))
        self.hi_line = pg.InfiniteLine(pos=RANGE_MAX, angle=0,
                                       pen=pg.mkPen(YELLOW, style=Qt.DashLine))
        self.plot.addItem(self.lo_line)
        self.plot.addItem(self.hi_line)
        self.alarm_banner = QLabel("")
        self.alarm_banner.setStyleSheet(BANNER_INFO)
        self.alarm_banner.hide()

        plot_wrap = QVBoxLayout()
        plot_wrap.addWidget(self.plot, 1)
        plot_wrap.addWidget(self.alarm_banner)

        # --- Гистограмма ---
        self.hist = pg.PlotWidget(title="Распределение значений")
        self.hist.setLabel("bottom", "Значение")
        self.hist.setLabel("left", "Сколько раз")
        self.hist.showGrid(y=True, alpha=0.2)
        edges = np.linspace(HIST_LO, HIST_HI, HIST_BINS + 1)
        self.bar = pg.BarGraphItem(x0=edges[:-1], x1=edges[1:],
                                   height=np.zeros(HIST_BINS),
                                   brush=UI_ACCENT, pen=None)
        self.hist.addItem(self.bar)

        # --- Журнал аварий ---
        self.err_title = QLabel("Журнал неисправностей")
        self.err_title.setObjectName("errorsTitle")
        self.err_list = QListWidget()

        # --- Нижняя панель ---
        self.port_box = QComboBox()
        self.port_box.addItems([PORT_NAME, "/dev/ttyACM0", "COM3"])
        self.speed_box = QComboBox()
        self.speed_box.addItems(["9600", "19200", "57600", "115200"])
        self.start_btn = QPushButton("Старт")
        self.start_btn.clicked.connect(self.toggle)
        self.report_btn = QPushButton("Отчёт")
        self.report_btn.clicked.connect(self.on_report)
        self.dot = QFrame(); self.dot.setObjectName("indicator")
        self.dot.setFixedSize(14, 14)
        self.dot.setStyleSheet("background:#555; border-radius:7px;")

        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("Порт:"))
        bottom.addWidget(self.port_box, 1)
        bottom.addWidget(QLabel("Скорость:"))
        bottom.addWidget(self.speed_box)
        bottom.addWidget(self.start_btn)
        bottom.addWidget(self.report_btn)
        bottom.addWidget(self.dot)

        # --- Компоновка ---
        center = QVBoxLayout()
        center.addLayout(plot_wrap, 3)
        center.addWidget(self.hist, 1)

        right = QVBoxLayout()
        right.addWidget(self.err_title)
        right.addWidget(self.err_list, 1)

        columns = QHBoxLayout()
        columns.setContentsMargins(16, 16, 16, 8)
        columns.setSpacing(16)
        left_wrap = QWidget(); left_wrap.setFixedWidth(230); left_wrap.setLayout(left)
        center_wrap = QWidget(); center_wrap.setLayout(center)
        right_wrap = QWidget(); right_wrap.setFixedWidth(250); right_wrap.setLayout(right)
        columns.addWidget(left_wrap)
        columns.addWidget(center_wrap, 1)
        columns.addWidget(right_wrap)

        outer = QVBoxLayout(); outer.setContentsMargins(0, 0, 0, 12)
        outer.addLayout(columns, 1)
        outer.addLayout(bottom)
        central = QWidget(); central.setLayout(outer)
        self.setCentralWidget(central)

        self.timer = QTimer()
        self.timer.timeout.connect(self.refresh)
        self.timer.start(50)

    def _update_reports_label(self):
        n, mb = reports_usage()
        self.reports_label.setText(f"Отчёты: {n} шт., {mb:.1f} из {MAX_REPORTS_MB} МБ")

    def _show_banner(self, text, css, hold):
        """Единая точка показа плашки: текст, стиль и срок жизни."""
        self.alarm_banner.setText(text)
        self.alarm_banner.setStyleSheet(css)
        self.alarm_banner.show()
        self.banner_hold = max(self.banner_hold, _time.monotonic() + hold)

    def toggle(self):
        self.running = not self.running
        self.start_btn.setText("Стоп" if self.running else "Старт")
        self.status_label.setText("Идёт приём данных" if self.running else "Остановлено")
        self.status_label.setStyleSheet("color: #9a9ab5;")
        self.dot.setStyleSheet("background:#555; border-radius:7px;")
        self.alarm_text = None
        self.banner_hold = 0.0
        self._kind = None
        self.alarm_banner.hide()

    def new_event(self):
        if TEST_MODE:
            if random.random() < 0.008:
                return ("error", random.choice([
                    "ALARM: датчик не отвечает",
                    "ALARM: обрыв линии связи",
                    "ERR: перегрев сенсора",
                ]))
            return ("data", 2.2 + 1.0 * random.random() + 0.15 * random.random())
        return read_from_port()

    def on_report(self):
        if not self.raw:
            self._show_banner("Нет данных для отчёта — сначала запустите приём.",
                              BANNER_INFO, BANNER_HOLD_INFO)
            return
        path = save_session_report(self.raw, self.alarms_by_minute,
                                   self.session_start)
        self._show_banner(f"Отчёт сохранён: {path}", BANNER_OK, BANNER_HOLD_INFO)
        self._update_reports_label()

    def refresh(self):
        now = _time.monotonic()

        if self.running:
            ev = self.new_event()
            if ev is not None:
                kind, payload = ev
                if kind == "data":
                    self.t += 0.05
                    self.smooth = payload if self.smooth is None else \
                        0.85 * self.smooth + 0.15 * payload
                    self.values.append((self.t, payload, self.smooth))
                    self.raw.append((self.t, payload))
                else:
                    self.alarms_by_minute[int(self.t // 60)] += 1
                    stamp = datetime.now().strftime("%H:%M:%S")
                    self.errors.appendleft(f"[{stamp}]  {payload}")
                    self.err_list.clear()
                    for e in self.errors:
                        QListWidgetItem(e, self.err_list)
                    self.c_err.setText(str(len(self.errors)))
                    self.alarm_text = payload
                    self.banner_hold = max(self.banner_hold,
                                           now + BANNER_HOLD_ALARM)
                    self._kind = None       # плашка обновится немедленно

        if self.values:
            xs, ys, sm = zip(*self.values)
            self.curve.setData(xs, ys)
            self.smooth_curve.setData(xs, sm)
            cur, lo, hi = ys[-1], min(ys), max(ys)
            avg = sum(ys) / len(ys)
            self.value_label.setText(f"{cur:.2f}")
            self.c_min.setText(f"{lo:.2f}")
            self.c_max.setText(f"{hi:.2f}")
            self.c_avg.setText(f"{avg:.2f}")
            counts, _ = np.histogram(np.asarray(ys), bins=HIST_BINS,
                                     range=(HIST_LO, HIST_HI))
            self.bar.setOpts(height=counts)

        # --- Статус с анти-миганием ---
        if self.alarm_text is not None and now >= self.banner_hold:
            self.alarm_text = None          # авария «истекла»

        out = bool(self.values) and (ys[-1] < RANGE_MIN or ys[-1] > RANGE_MAX)

        if self.alarm_text is not None:
            kind, text = "ALARM", f"⚠ АВАРИЯ: {self.alarm_text}"
        elif out:
            kind = "WARN"
            text = (f"⚠ Внимание: значение {ys[-1]:.2f} вне диапазона "
                    f"[{RANGE_MIN} … {RANGE_MAX}]")
            self.banner_hold = max(self.banner_hold, now + BANNER_HOLD_WARN)
        elif now < self.banner_hold:
            return                          # HOLD: держим как есть, не мигаем
        else:
            kind, text = "OK", None

        if kind != self._kind or kind == "ALARM":
            self._kind = kind
            if kind == "ALARM":
                self.alarm_banner.setText(text)
                self.alarm_banner.setStyleSheet(BANNER_ALARM)
                self.alarm_banner.show()
                self.status_label.setText("АВАРИЯ")
                self.status_label.setStyleSheet("color: #ff7a7a;")
                self.dot.setStyleSheet(f"background:{RED}; border-radius:7px;")
            elif kind == "WARN":
                self.alarm_banner.setText(text)
                self.alarm_banner.setStyleSheet(BANNER_WARN)
                self.alarm_banner.show()
                self.status_label.setText("ПРЕДУПРЕЖДЕНИЕ")
                self.status_label.setStyleSheet(f"color: {YELLOW};")
                self.dot.setStyleSheet(f"background:{YELLOW}; border-radius:7px;")
            else:
                self.alarm_banner.hide()
                self.status_label.setText("Норма")
                self.status_label.setStyleSheet(f"color: {GREEN};")
                self.dot.setStyleSheet(f"background:{GREEN}; border-radius:7px;")

    def closeEvent(self, event):
        # Автоотчёт при закрытии окна, если сессия писала данные
        if self.raw:
            try:
                save_session_report(self.raw, self.alarms_by_minute,
                                    self.session_start)
            except OSError:
                pass
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = Monitor()
    win.show()
    sys.exit(app.exec())
