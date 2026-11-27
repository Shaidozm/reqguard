"""Окно для ввода API-ключа Gemini в .env (ключ вводит сам пользователь)."""
import re
import tkinter as tk
from pathlib import Path

ENV = Path(__file__).resolve().parent / ".env"
EXAMPLE = Path(__file__).resolve().parent / ".env.example"


def save():
    key = entry.get().strip()
    if len(key) < 20 or " " in key:
        status.config(text="Кілт қате сияқты. Қайта көшіріп қойыңыз.", fg="#c0392b")
        return
    text = ENV.read_text(encoding="utf-8") if ENV.exists() else EXAMPLE.read_text(encoding="utf-8")
    if re.search(r"^GEMINI_API_KEY=.*$", text, flags=re.M):
        text = re.sub(r"^GEMINI_API_KEY=.*$", "GEMINI_API_KEY=" + key, text, flags=re.M)
    else:
        text = "GEMINI_API_KEY=" + key + "\n" + text
    ENV.write_text(text, encoding="utf-8")
    status.config(text="✔ Сақталды! Терезені жауып, Claude-қа «дайын» деп жазыңыз.", fg="#0a7d5a")
    entry.delete(0, tk.END)


def paste():
    try:
        entry.delete(0, tk.END)
        entry.insert(0, root.clipboard_get().strip())
        status.config(text="Қойылды. Енді «Сақтау» батырмасын басыңыз.", fg="#333")
    except tk.TclError:
        status.config(text="Буфер бос. Алдымен AI Studio-да кілтті көшіріңіз.", fg="#c0392b")


root = tk.Tk()
root.title("Gemini API кілтін сақтау")
root.geometry("560x230")
root.attributes("-topmost", True)
tk.Label(root, text="1) AI Studio-да кілттің 📋 белгішесін басыңыз\n2) «Буферден қою» → 3) «Сақтау»",
         font=("Segoe UI", 11), justify="left").pack(pady=(14, 8))
entry = tk.Entry(root, width=55, font=("Segoe UI", 11), show="•")
entry.pack(pady=4)
row = tk.Frame(root)
row.pack(pady=8)
tk.Button(row, text="Буферден қою", font=("Segoe UI", 11), command=paste).pack(side="left", padx=6)
tk.Button(row, text="Сақтау", font=("Segoe UI", 11, "bold"), bg="#0a7d5a", fg="white",
          command=save).pack(side="left", padx=6)
status = tk.Label(root, text="", font=("Segoe UI", 10))
status.pack()
root.mainloop()
