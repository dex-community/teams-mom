"""Cross-platform control panel for teams-mom (tkinter, no third-party GUI deps).

Tabs: Dashboard, Trascrizioni, Chat trascrizioni, Impostazioni.
Long operations run in background threads; the UI is updated through a queue.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

import teams_mom as core

CONFIG_PATH = Path.home() / ".teams-mom" / "config.json"
DEFAULTS = {
    "outdir": str(Path.home() / "teams-mom"),
    "account": "auto",
    "interval": 300,
    "timeout": 300,
    "language": "",
    "backend": "copilot",
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-4o-mini",
    "save_api_key": False,
    "api_key": "",
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.is_file():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(cfg)
    if not payload.get("save_api_key"):
        payload["api_key"] = ""
    CONFIG_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass


def app_command() -> list[str]:
    """Executable (and script, when running from source) for child processes."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).with_name("teams_mom.py"))]


class MomApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.cfg = load_config()
        self.events: queue.Queue = queue.Queue()
        self.watch_proc: subprocess.Popen | None = None
        self.chat_history: list[tuple[str, str]] = []
        root.title("teams-mom — verbali automatici")
        root.geometry("980x680")
        root.minsize(880, 600)

        ttk.Label(root, text="teams-mom · verbali da trascrizioni Teams", font=("Segoe UI", 15, "bold")).pack(
            anchor="w", padx=14, pady=(12, 6)
        )
        self.status = ttk.Label(root, text="Stato: fermo", foreground="#8a4b00")
        self.status.pack(anchor="w", padx=14)

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=10)
        self.tab_dash = ttk.Frame(self.tabs)
        self.tab_trans = ttk.Frame(self.tabs)
        self.tab_chat = ttk.Frame(self.tabs)
        self.tab_settings = ttk.Frame(self.tabs)
        for tab, name in (
            (self.tab_dash, "Dashboard"),
            (self.tab_trans, "Trascrizioni"),
            (self.tab_chat, "Chat trascrizioni"),
            (self.tab_settings, "Impostazioni"),
        ):
            self.tabs.add(tab, text=name)

        self._build_dashboard()
        self._build_transcripts()
        self._build_chat()
        self._build_settings()
        self.root.after(250, self._drain_events)
        self.refresh_status()

    # ---------- helpers ----------
    def _run(self, fn, done=None) -> None:
        def worker() -> None:
            try:
                result = fn()
                self.events.put(("done", result, done))
            except Exception as exc:  # noqa: BLE001 - UI shows readable error
                self.events.put(("error", exc, done))

        threading.Thread(target=worker, daemon=True).start()

    def _drain_events(self) -> None:
        while True:
            try:
                kind, payload, done = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "error":
                messagebox.showerror("teams-mom", str(payload))
                self._log(f"ERROR: {payload}")
            elif done:
                done(payload)
        self.root.after(250, self._drain_events)

    def _log(self, text: str) -> None:
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", text.rstrip() + "\n")
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def _child(self, subcommand: str, extra: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        cmd = app_command() + [subcommand, "--outdir", self.cfg["outdir"]]
        cmd += extra or []
        env = os.environ.copy()
        if self.cfg.get("api_key"):
            env["OPENAI_API_KEY"] = self.cfg["api_key"]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=900)

    def _generation_args(self) -> list[str]:
        return [
            "--backend", self.cfg["backend"],
            "--base-url", self.cfg["base_url"],
            "--model", self.cfg["model"],
            "--language", self.cfg.get("language", ""),
        ]

    def _account_args(self) -> list[str]:
        return ["--account", self.cfg["account"]]

    def refresh_status(self) -> None:
        alive = core.cdp_alive(int(os.environ.get("TT_CDP_PORT", "9222")))
        running = self.watch_proc is not None and self.watch_proc.poll() is None
        state = "In esecuzione" if running else "Fermo"
        self.status.configure(
            text=f"Stato: {state} · browser Teams: {'attivo' if alive else 'non attivo'} · cartella: {self.cfg['outdir']}",
            foreground="#0a6b2d" if running else "#8a4b00",
        )
        self.watch_btn.configure(text="Ferma watch" if running else "Avvia watch")
        self.root.after(5000, self.refresh_status)

    def _transcript_files(self) -> list[Path]:
        folder = Path(self.cfg["outdir"]) / "_transcripts"
        if not folder.is_dir():
            return []
        return sorted(folder.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)

    def _refresh_transcripts(self, *_) -> None:
        files = self._transcript_files()
        self.trans_list.configure(values=[p.name for p in files])
        if files:
            self.trans_list.current(0)
            self._transcript_selected()
        self.count_label.configure(text=f"{len(files)} trascrizione/i · {len(list(Path(self.cfg['outdir']).glob('MoM_*.md')))} verbale/i")

    def _transcript_selected(self, *_) -> None:
        files = self._transcript_files()
        idx = self.trans_list.current()
        self.selected_transcript = files[idx] if files and idx >= 0 else None
        self.chat_transcript.configure(values=[p.name for p in files])

    def _selected_or_error(self) -> Path | None:
        if self.selected_transcript is None:
            messagebox.showinfo("teams-mom", "Seleziona prima una trascrizione.")
            return None
        return self.selected_transcript

    # ---------- Dashboard ----------
    def _build_dashboard(self) -> None:
        box = ttk.Frame(self.tab_dash)
        box.pack(fill="x", padx=12, pady=12)
        self.watch_btn = ttk.Button(box, text="Avvia watch", command=self.toggle_watch)
        self.watch_btn.grid(row=0, column=0, padx=4, pady=4, sticky="ew")
        ttk.Button(box, text="Esegui una volta", command=self.run_once).grid(row=0, column=1, padx=4, pady=4, sticky="ew")
        ttk.Button(box, text="Controlla prerequisiti", command=self.check_prereqs).grid(row=0, column=2, padx=4, pady=4, sticky="ew")
        ttk.Button(box, text="Login Copilot", command=self.login_copilot).grid(row=1, column=0, padx=4, pady=4, sticky="ew")
        ttk.Button(box, text="Apri cartella output", command=self.open_output).grid(row=1, column=1, padx=4, pady=4, sticky="ew")
        ttk.Button(box, text="Aggiorna stato", command=self.refresh_status).grid(row=1, column=2, padx=4, pady=4, sticky="ew")
        for i in range(3):
            box.columnconfigure(i, weight=1)
        self.log_widget = scrolledtext.ScrolledText(self.tab_dash, height=20, wrap="word")
        self.log_widget.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.log_widget.configure(state="disabled")
        self._log("Pronto. Usa i pulsanti sopra per gestire l'app.")

    def toggle_watch(self) -> None:
        if self.watch_proc and self.watch_proc.poll() is None:
            self.watch_proc.terminate()
            self.watch_proc = None
            self._log("Watcher fermato.")
            self.refresh_status()
            return
        outdir = Path(self.cfg["outdir"])
        outdir.mkdir(parents=True, exist_ok=True)
        logfile = (outdir / "app.log").open("a", encoding="utf-8")
        cmd = app_command() + [
            "watch", "--outdir", str(outdir),
            "--interval", str(self.cfg["interval"]),
            "--account", self.cfg["account"],
        ] + self._generation_args()
        env = os.environ.copy()
        if self.cfg.get("api_key"):
            env["OPENAI_API_KEY"] = self.cfg["api_key"]
        self.watch_proc = subprocess.Popen(cmd, stdout=logfile, stderr=subprocess.STDOUT, cwd=outdir, env=env)
        self._log(f"Watcher avviato (PID {self.watch_proc.pid}). Log: {outdir / 'app.log'}")
        self.refresh_status()

    def check_prereqs(self) -> None:
        self._log("Controllo prerequisiti…")

        def done(result: subprocess.CompletedProcess[str]) -> None:
            self._log((result.stdout or "") + (result.stderr or ""))

        self._run(lambda: self._child("check"), done)

    def login_copilot(self) -> None:
        self._log("Apertura finestra di login Copilot…")

        def done(result: subprocess.CompletedProcess[str]) -> None:
            self._log((result.stdout or "") + (result.stderr or ""))

        self._run(lambda: self._child("login"), done)

    def run_once(self) -> None:
        if self.cfg["account"] == "personal" and not self._recap_url.get().strip():
            messagebox.showinfo("teams-mom", "Con account personale incolla il Recap URL nella tab Trascrizioni.")
            return
        extra = self._account_args() + self._generation_args()
        url = self._recap_url.get().strip()
        if url:
            extra += ["--url", url]

        def done(result: subprocess.CompletedProcess[str]) -> None:
            self._log((result.stdout or "") + (result.stderr or ""))
            self._refresh_transcripts()

        self._log("Esecuzione pipeline una volta…")
        self._run(lambda: self._child("run", extra), done)

    def open_output(self) -> None:
        folder = self.cfg["outdir"]
        if os.name == "nt":
            os.startfile(folder)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder])
        else:
            subprocess.Popen(["xdg-open", folder])

    # ---------- Trascrizioni ----------
    def _build_transcripts(self) -> None:
        ttk.Label(self.tab_trans, text="Recap URL (necessario con account personale):").pack(anchor="w", padx=12, pady=(12, 2))
        self._recap_url = ttk.Entry(self.tab_trans, width=90)
        self._recap_url.pack(fill="x", padx=12)
        bar = ttk.Frame(self.tab_trans)
        bar.pack(fill="x", padx=12, pady=8)
        ttk.Button(bar, text="Scarica da URL", command=self.download_url).grid(row=0, column=0, padx=3)
        ttk.Button(bar, text="Importa .txt/.docx", command=self.import_transcript).grid(row=0, column=1, padx=3)
        ttk.Button(bar, text="Genera MoM", command=self.generate_selected_mom).grid(row=0, column=2, padx=3)
        ttk.Button(bar, text="Aggiorna elenco", command=self._refresh_transcripts).grid(row=0, column=3, padx=3)
        ttk.Label(self.tab_trans, text="Trascrizioni disponibili:").pack(anchor="w", padx=12)
        self.trans_list = ttk.Combobox(self.tab_trans, state="readonly", width=100)
        self.trans_list.pack(fill="x", padx=12, pady=4)
        self.trans_list.bind("<<ComboboxSelected>>", self._transcript_selected)
        self.count_label = ttk.Label(self.tab_trans, text="")
        self.count_label.pack(anchor="w", padx=12)
        self.selected_transcript: Path | None = None
        self._refresh_transcripts()

    def download_url(self) -> None:
        url = self._recap_url.get().strip()
        if not url:
            messagebox.showinfo("teams-mom", "Incolla prima un Recap URL.")
            return
        extra = ["--url", url, "--account", self.cfg["account"]]
        if self.cfg["account"] == "personal":
            extra += ["--download-only"] if False else []

        def done(result: subprocess.CompletedProcess[str]) -> None:
            self._log((result.stdout or "") + (result.stderr or ""))
            self._refresh_transcripts()

        self._run(lambda: self._child("extract", extra), done)

    def import_transcript(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Trascrizioni", "*.txt *.docx"), ("Tutti", "*.*")])
        if not path:
            return
        outdir = Path(self.cfg["outdir"]) / "_transcripts"
        outdir.mkdir(parents=True, exist_ok=True)
        try:
            from transcript_formats import load_transcript

            normalised = load_transcript(Path(path))
            target = outdir / f"{normalised.meeting_date}_{core.sanitize_filename(normalised.subject)}.txt"
            target.write_text(normalised.text, encoding="utf-8")
            self._log(f"Importata trascrizione: {target.name}")
            self._refresh_transcripts()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("teams-mom", str(exc))

    def generate_selected_mom(self) -> None:
        path = self._selected_or_error()
        if path is None:
            return

        def work() -> str:
            cfg = core.Config(
                outdir=Path(self.cfg["outdir"]),
                transcript=path,
                backend=self.cfg["backend"],
                base_url=self.cfg["base_url"],
                model=self.cfg["model"],
                api_key=self.cfg.get("api_key", ""),
                language=self.cfg.get("language", ""),
                timeout=int(self.cfg["timeout"]),
            )
            data = core.get_transcript(cfg)
            answer = core.generate_mom(cfg, data)
            return str(core.save_mom(cfg, data, answer).resolve())

        def done(target: str) -> None:
            self._log(f"MoM generato: {target}")
            self._refresh_transcripts()

        self._log("Generazione MoM in corso…")
        self._run(work, done)

    # ---------- Chat ----------
    def _build_chat(self) -> None:
        top = ttk.Frame(self.tab_chat)
        top.pack(fill="x", padx=12, pady=10)
        ttk.Label(top, text="Trascrizione:").grid(row=0, column=0, sticky="w")
        self.chat_transcript = ttk.Combobox(top, state="readonly", width=70)
        self.chat_transcript.grid(row=0, column=1, sticky="ew", padx=4)
        top.columnconfigure(1, weight=1)
        self.chat_view = scrolledtext.ScrolledText(self.tab_chat, height=24, wrap="word")
        self.chat_view.pack(fill="both", expand=True, padx=12)
        self.chat_view.configure(state="disabled")
        bottom = ttk.Frame(self.tab_chat)
        bottom.pack(fill="x", padx=12, pady=10)
        self.chat_input = ttk.Entry(bottom)
        self.chat_input.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.chat_input.bind("<Return>", lambda _: self.send_chat())
        ttk.Button(bottom, text="Invia", command=self.send_chat).pack(side="left", padx=2)
        ttk.Button(bottom, text="Genera MoM da chat", command=self.mom_from_chat).pack(side="left", padx=2)
        ttk.Button(bottom, text="Pulisci chat", command=self.clear_chat).pack(side="left", padx=2)

    def _append_chat(self, role: str, text: str) -> None:
        self.chat_view.configure(state="normal")
        self.chat_view.insert("end", f"{role}: {text}\n\n")
        self.chat_view.see("end")
        self.chat_view.configure(state="disabled")

    def clear_chat(self) -> None:
        self.chat_history.clear()
        self.chat_view.configure(state="normal")
        self.chat_view.delete("1.0", "end")
        self.chat_view.configure(state="disabled")

    def _client(self):
        from ai_openai import OpenAICompatClient

        return OpenAICompatClient(
            base_url=self.cfg["base_url"],
            api_key=self.cfg.get("api_key", ""),
            model=self.cfg["model"],
            timeout=int(self.cfg["timeout"]),
        )

    def _chat_transcript_text(self) -> str:
        files = self._transcript_files()
        idx = self.chat_transcript.current()
        if not files or idx < 0:
            raise ValueError("Seleziona una trascrizione nella tab Trascrizioni o nel menu Chat.")
        return files[idx].read_text(encoding="utf-8", errors="replace")

    def send_chat(self) -> None:
        question = self.chat_input.get().strip()
        if not question:
            return
        self.chat_input.delete(0, "end")
        self._append_chat("Tu", question)

        def work() -> str:
            return self._client().chat_about_transcript(self._chat_transcript_text(), question, self.cfg.get("language", ""))

        def done(answer: str) -> None:
            self._append_chat("AI", answer)

        self._run(work, done)

    def mom_from_chat(self) -> None:
        def work() -> str:
            from transcript_formats import normalise

            raw = self._chat_transcript_text()
            parsed = normalise(raw)
            answer = self._client().generate_mom(parsed.text, parsed.subject, parsed.meeting_date, self.cfg.get("language", ""))
            cfg = core.Config(outdir=Path(self.cfg["outdir"]))
            data = core.TranscriptData(parsed.text, parsed.subject, parsed.meeting_date, {}, "file")
            return str(core.save_mom(cfg, data, answer).resolve())

        def done(target: str) -> None:
            self._append_chat("Sistema", f"MoM salvato: {target}")
            self._refresh_transcripts()

        self._run(work, done)

    # ---------- Impostazioni ----------
    def _build_settings(self) -> None:
        frame = ttk.Frame(self.tab_settings)
        frame.pack(fill="both", expand=True, padx=16, pady=14)
        self.vars: dict[str, tk.Variable] = {}
        rows = [
            ("outdir", "Cartella output", "str"),
            ("account", "Account (auto/business/personal)", "combo:account"),
            ("interval", "Intervallo watch (secondi)", "int"),
            ("timeout", "Timeout AI (secondi)", "int"),
            ("language", "Lingua MoM (vuota = transcript)", "str"),
            ("backend", "Backend (copilot/openai)", "combo:backend"),
            ("base_url", "Base URL OpenAI-compatible", "str"),
            ("model", "Modello", "str"),
            ("api_key", "API key (non salvata di default)", "secret"),
        ]
        for i, (key, label, kind) in enumerate(rows):
            ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w", pady=5)
            if kind.startswith("combo:"):
                values = ["auto", "business", "personal"] if key == "account" else ["copilot", "openai"]
                var = tk.StringVar(value=str(self.cfg[key]))
                widget = ttk.Combobox(frame, textvariable=var, values=values, state="readonly", width=58)
            elif kind == "int":
                var = tk.IntVar(value=int(self.cfg[key]))
                widget = ttk.Entry(frame, textvariable=var, width=60)
            elif kind == "secret":
                var = tk.StringVar(value=str(self.cfg.get("api_key", "")))
                widget = ttk.Entry(frame, textvariable=var, width=60, show="*")
            else:
                var = tk.StringVar(value=str(self.cfg[key]))
                widget = ttk.Entry(frame, textvariable=var, width=60)
            widget.grid(row=i, column=1, sticky="ew", pady=5, padx=8)
            self.vars[key] = var
        self.save_key_var = tk.BooleanVar(value=bool(self.cfg.get("save_api_key")))
        ttk.Checkbutton(frame, text="Salva la API key nel profilo locale (~/.teams-mom/config.json, 0600)", variable=self.save_key_var).grid(
            row=len(rows), column=1, sticky="w", pady=6, padx=8
        )
        ttk.Button(frame, text="Salva impostazioni", command=self.save_settings).grid(row=len(rows) + 1, column=1, sticky="w", pady=10, padx=8)
        frame.columnconfigure(1, weight=1)
        ttk.Label(
            frame,
            text="La chiave non viene mai inclusa nel repository. Per backend OpenAI serve un endpoint compatibile con /chat/completions.",
            foreground="#555555",
        ).grid(row=len(rows) + 2, column=0, columnspan=2, sticky="w", pady=4)

    def save_settings(self) -> None:
        for key, var in self.vars.items():
            self.cfg[key] = var.get()
        self.cfg["save_api_key"] = bool(self.save_key_var.get())
        save_config(self.cfg)
        messagebox.showinfo("teams-mom", "Impostazioni salvate.")
        self.refresh_status()


def launch_gui() -> None:
    root = tk.Tk()
    MomApp(root)
    root.mainloop()
