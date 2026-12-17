#!/usr/bin/env python3
"""
Model Toolkit - a window for the model tools, so nothing has to be typed in a terminal.

Start it by double-clicking "Start Toolkit.bat" (Windows), or with:  python toolkit_app.py

Pick a job on the left, fill in the boxes (use Folder... / File... to pick paths),
press Run. The output shows at the bottom. Boxes are remembered for next time.

The forms are built from the tools' own options, so they stay right when a tool changes.
Jobs that work the graphics card ask before starting, and every job can be stopped
automatically if the card gets too hot.
"""

from __future__ import annotations

import argparse
import codecs
import importlib
import json
import os
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

HERE = Path(__file__).resolve().parent
SETTINGS = Path.home() / ".model_toolkit_settings.json"
WINDOWS = os.name == "nt"

# Boxes that hold a folder or file path get Folder... / File... buttons.
PATH_BOXES = {
    "model", "model_a", "model_b", "split_dir", "recipe", "recording", "original_split", "edited_split",
    "output", "check", "config", "data", "direction", "file", "from_dir", "input_npy", "push_direction",
    "refusal_phrases", "set_a", "set_b",
}

# (name shown in the list, tool file, sub-command or None, uses the graphics card hard)
JOBS = [
    ("Take a model apart", "split_model", None, False),
    ("Put a model back together", "rejoin_model", None, False),
    ("Edit a model", "edit_model", None, False),
    ("Build a model from other models", "assemble_model", None, False),
    ("Teach a model (training)", "train_model", None, True),
    ("Talk to a model", "mimic", "generate", True),
    ("Compare two models' answers", "mimic", "talk-compare", True),
    ("Find a direction", "mimic", "direction", True),
    ("Find the best layer to edit", "mimic", "search", True),
    ("List a model's pieces", "mimic", "pieces", False),
    ("Record one piece", "mimic", "record", True),
    ("Run one piece on its own", "mimic", "run", False),
    ("Compare one piece before and after an edit", "mimic", "compare", False),
]


# --------------------------------------------------------------------------
# reading each tool's options
# --------------------------------------------------------------------------

class _Captured(Exception):
    def __init__(self, parser):
        self.parser = parser


def capture_parser(module) -> argparse.ArgumentParser:
    """Run the tool's main() just far enough to get its option parser, then stop."""
    original = argparse.ArgumentParser.parse_args

    def grab(self, *a, **k):
        raise _Captured(self)

    argparse.ArgumentParser.parse_args = grab
    try:
        module.main()
    except _Captured as c:
        return c.parser
    finally:
        argparse.ArgumentParser.parse_args = original
    raise RuntimeError(f"{module.__name__} has no option parser")


def form_actions(parser: argparse.ArgumentParser) -> list:
    return [a for a in parser._actions
            if not isinstance(a, (argparse._HelpAction, argparse._SubParsersAction, argparse._VersionAction))]


def subparsers_of(parser: argparse.ArgumentParser) -> dict:
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            return dict(a.choices)
    return {}


def sub_help(parser: argparse.ArgumentParser, name: str) -> str:
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for ch in a._choices_actions:
                if ch.dest == name:
                    return ch.help or ""
    return ""


def load_jobs():
    """Every job with its parser. Tools that fail to load are reported, not hidden."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    jobs, problems, parsers, modules = [], [], {}, {}
    for tool in dict.fromkeys(j[1] for j in JOBS):
        try:
            modules[tool] = importlib.import_module(tool)
            parsers[tool] = capture_parser(modules[tool])
        except Exception as exc:  # noqa: BLE001 - shown to the user
            problems.append(f"{tool}.py could not be loaded: {exc}")
    listed = set()
    for name, tool, sub, heavy in JOBS:
        if tool not in parsers:
            continue
        p = parsers[tool]
        if sub is None:
            jobs.append(dict(name=name, tool=tool, sub=None, heavy=heavy, parser=p,
                             about=p.description or "", doc=modules[tool].__doc__ or ""))
        else:
            subs = subparsers_of(p)
            if sub in subs:
                listed.add((tool, sub))
                jobs.append(dict(name=name, tool=tool, sub=sub, heavy=heavy, parser=subs[sub],
                                 about=sub_help(p, sub), doc=modules[tool].__doc__ or ""))
    # sub-commands added to a tool later still show up, under their own name
    for tool, p in parsers.items():
        for sub, sp in subparsers_of(p).items():
            if (tool, sub) not in listed:
                jobs.append(dict(name=f"{tool}: {sub}", tool=tool, sub=sub, heavy=True, parser=sp,
                                 about=sub_help(p, sub), doc=modules[tool].__doc__ or ""))
    return jobs, problems


def is_flag(a) -> bool:
    return isinstance(a, (argparse._StoreTrueAction, argparse._StoreFalseAction))


def is_list(a) -> bool:
    return isinstance(a, argparse._AppendAction) or a.nargs in ("*", "+")


def is_needed(a) -> bool:
    return (not a.option_strings and a.nargs not in ("?", "*")) or bool(a.required)


def title_of(a) -> str:
    name = a.dest if not a.option_strings else max(a.option_strings, key=len).lstrip("-")
    return name.replace("_", " ").replace("-", " ").capitalize()


def default_text(a) -> str:
    d = a.default
    if d is None or d is argparse.SUPPRESS or isinstance(d, (bool, list)):
        return ""
    return str(d)


# --------------------------------------------------------------------------
# the window
# --------------------------------------------------------------------------

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.proc = None
        self.stopped = False
        self.out_q: queue.Queue = queue.Queue()
        self.fields = {}
        self.job = None
        self.temp = None
        self.settings = self.read_settings()

        root.title("Model Toolkit")
        root.geometry("1180x800")
        root.minsize(900, 600)
        style = ttk.Style()
        if "vista" not in style.theme_names():
            style.theme_use("clam")
        style.configure("Title.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Name.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Hint.TLabel", foreground="#555555")
        style.configure("Section.TLabel", font=("Segoe UI", 11, "bold"), foreground="#1f4e8c")
        style.configure("Run.TButton", font=("Segoe UI", 11, "bold"))

        self.jobs, problems = load_jobs()

        outer = ttk.PanedWindow(root, orient="horizontal")
        outer.pack(fill="both", expand=True)

        # left: list of jobs
        left = ttk.Frame(outer, padding=8)
        outer.add(left, weight=0)
        ttk.Label(left, text="What do you want to do?", style="Section.TLabel").pack(anchor="w", pady=(0, 6))
        self.job_list = tk.Listbox(left, width=34, activestyle="none", font=("Segoe UI", 11),
                                   exportselection=False, selectbackground="#1f4e8c")
        for j in self.jobs:
            self.job_list.insert("end", ("  ⚡ " if j["heavy"] else "     ") + j["name"])
        self.job_list.pack(fill="both", expand=True)
        self.job_list.bind("<<ListboxSelect>>", lambda e: self.pick_job())
        ttk.Label(left, text="⚡ = works the graphics card", style="Hint.TLabel").pack(anchor="w", pady=(6, 0))
        ttk.Button(left, text="Read STEPS.txt", command=self.show_steps).pack(fill="x", pady=(8, 0))
        ttk.Button(left, text="Open the toolkit folder", command=lambda: open_path(HERE)).pack(fill="x", pady=(4, 0))

        # right: form on top, output below
        right = ttk.PanedWindow(outer, orient="vertical")
        outer.add(right, weight=1)

        top = ttk.Frame(right, padding=(10, 8))
        right.add(top, weight=3)
        head = ttk.Frame(top)
        head.pack(fill="x")
        self.title = ttk.Label(head, text="Pick a job on the left", style="Title.TLabel")
        self.title.pack(side="left")
        self.more_btn = ttk.Button(head, text="How this works", command=self.show_doc, state="disabled")
        self.more_btn.pack(side="right")
        self.about = ttk.Label(top, text="", style="Hint.TLabel", wraplength=780, justify="left")
        self.about.pack(fill="x", pady=(2, 6))

        holder = ttk.Frame(top)
        holder.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(holder, highlightthickness=0)
        bar = ttk.Scrollbar(holder, orient="vertical", command=self.canvas.yview)
        self.form = ttk.Frame(self.canvas)
        self.form.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.form_win = self.canvas.create_window((0, 0), window=self.form, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.form_win, width=e.width))
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.canvas.bind_all("<MouseWheel>", self.wheel)
        self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-3, "units"))
        self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(3, "units"))

        # the command that will run
        cmd_row = ttk.Frame(top)
        cmd_row.pack(fill="x", pady=(8, 0))
        ttk.Label(cmd_row, text="Command:").pack(side="left")
        self.cmd_var = tk.StringVar()
        ttk.Entry(cmd_row, textvariable=self.cmd_var, state="readonly").pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(cmd_row, text="Copy", command=self.copy_cmd).pack(side="left")

        btns = ttk.Frame(top)
        btns.pack(fill="x", pady=(8, 0))
        self.run_btn = ttk.Button(btns, text="▶  Run", style="Run.TButton", command=self.run, state="disabled")
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="■  Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(btns, text="Clear boxes", command=self.clear_form).pack(side="left", padx=(12, 0))
        self.guard_on = tk.BooleanVar(value=self.settings.get("_guard_on", True))
        self.guard_limit = tk.StringVar(value=str(self.settings.get("_guard_limit", 85)))
        ttk.Spinbox(btns, from_=60, to=95, width=4, textvariable=self.guard_limit).pack(side="right")
        ttk.Checkbutton(btns, text="Stop the job if the graphics card goes over (°C)",
                        variable=self.guard_on).pack(side="right", padx=4)

        bottom = ttk.Frame(right, padding=(10, 0, 10, 4))
        right.add(bottom, weight=2)
        ttk.Label(bottom, text="Output", style="Section.TLabel").pack(anchor="w")
        log_holder = ttk.Frame(bottom)
        log_holder.pack(fill="both", expand=True)
        self.log = tk.Text(log_holder, height=12, wrap="word", font=("Consolas", 10),
                           background="#111418", foreground="#e6e6e6", insertbackground="#e6e6e6")
        log_bar = ttk.Scrollbar(log_holder, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=log_bar.set, state="disabled")
        self.log.tag_configure("me", foreground="#7fb3ff")
        self.log.tag_configure("bad", foreground="#ff7b7b")
        self.log.pack(side="left", fill="both", expand=True)
        log_bar.pack(side="right", fill="y")

        self.status = tk.StringVar(value="Ready.")
        self.gpu_status = tk.StringVar(value="Graphics card: checking...")
        sb = ttk.Frame(root, padding=(8, 2))
        sb.pack(fill="x", side="bottom")
        ttk.Label(sb, textvariable=self.status).pack(side="left")
        ttk.Label(sb, textvariable=self.gpu_status).pack(side="right")

        for p in problems:
            self.write(p + "\n", "bad")
        if not self.jobs:
            self.write("No tools could be loaded. Is numpy installed?  pip install numpy\n", "bad")

        root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(100, self.pump)
        threading.Thread(target=self.watch_gpu, daemon=True).start()
        last = self.settings.get("_last_job")
        names = [j["name"] for j in self.jobs]
        if last in names:
            self.job_list.selection_set(names.index(last))
            self.pick_job()

    # ---------------- form ----------------

    def pick_job(self):
        sel = self.job_list.curselection()
        if not sel:
            return
        self.save_form()
        self.job = self.jobs[sel[0]]
        self.title.configure(text=self.job["name"])
        self.about.configure(text=self.job["about"] or "")
        self.more_btn.configure(state="normal")
        self.run_btn.configure(state="normal" if self.proc is None else "disabled")
        self.build_form()
        self.canvas.yview_moveto(0)

    def build_form(self):
        for w in self.form.winfo_children():
            w.destroy()
        self.fields = {}
        saved = self.settings.get(self.job_key(), {})
        acts = form_actions(self.job["parser"])
        needed = [a for a in acts if is_needed(a)]
        optional = [a for a in acts if not is_needed(a)]
        row = 0
        for heading, group in (("Needed", needed), ("Options (leave empty to use the tool's default)", optional)):
            if not group:
                continue
            ttk.Label(self.form, text=heading, style="Section.TLabel").grid(row=row, column=0, columnspan=3,
                                                                            sticky="w", pady=(10, 4))
            row += 1
            for a in group:
                row = self.add_field(a, row, saved.get(a.dest))
        self.form.columnconfigure(1, weight=1)
        self.update_cmd()

    def add_field(self, a, row, saved):
        ttk.Label(self.form, text=title_of(a), style="Name.TLabel").grid(row=row, column=0, sticky="nw",
                                                                          padx=(0, 10), pady=(6, 0))
        hint = (a.help or "").replace("%%", "%")
        if a.choices:
            hint = (hint + "  " if hint else "") + "Choices: " + ", ".join(map(str, a.choices))
        if is_list(a):
            hint = (hint + "  " if hint else "") + "(One per line.)"
        if is_flag(a):
            var = tk.BooleanVar(value=bool(saved) if saved is not None else False)
            ttk.Checkbutton(self.form, variable=var, command=self.update_cmd).grid(row=row, column=1, sticky="w",
                                                                                   pady=(6, 0))
            self.fields[a.dest] = ("flag", a, var)
        elif a.choices:
            values = [""] + [str(c) for c in a.choices]
            var = tk.StringVar(value=saved if saved is not None else default_text(a))
            box = ttk.Combobox(self.form, values=values, textvariable=var, state="readonly")
            box.grid(row=row, column=1, sticky="ew", pady=(6, 0))
            box.bind("<<ComboboxSelected>>", lambda e: self.update_cmd())
            self.fields[a.dest] = ("text", a, var)
        elif is_list(a):
            text = tk.Text(self.form, height=3, font=("Segoe UI", 10), wrap="none")
            text.insert("1.0", saved if isinstance(saved, str) else "")
            text.grid(row=row, column=1, sticky="ew", pady=(6, 0))
            text.bind("<KeyRelease>", lambda e: self.update_cmd())
            self.fields[a.dest] = ("lines", a, text)
            if a.dest in PATH_BOXES:
                self.browse_buttons(row, lambda p, t=text: (t.insert("end", ("\n" if t.get("1.0", "end").strip() else "") + p),
                                                             self.update_cmd()))
        else:
            var = tk.StringVar(value=saved if saved is not None else default_text(a))
            entry = ttk.Entry(self.form, textvariable=var)
            entry.grid(row=row, column=1, sticky="ew", pady=(6, 0))
            var.trace_add("write", lambda *x: self.update_cmd())
            self.fields[a.dest] = ("text", a, var)
            if a.dest in PATH_BOXES:
                self.browse_buttons(row, var.set)
        if hint:
            ttk.Label(self.form, text=hint, style="Hint.TLabel", wraplength=640, justify="left").grid(
                row=row + 1, column=1, columnspan=2, sticky="w")
        return row + 2

    def browse_buttons(self, row, put):
        box = ttk.Frame(self.form)
        box.grid(row=row, column=2, sticky="w", padx=(6, 0), pady=(6, 0))

        def folder():
            p = filedialog.askdirectory(parent=self.root)
            if p:
                put(os.path.normpath(p))

        def file():
            p = filedialog.askopenfilename(parent=self.root)
            if p:
                put(os.path.normpath(p))

        ttk.Button(box, text="Folder...", width=8, command=folder).pack(side="left")
        ttk.Button(box, text="File...", width=6, command=file).pack(side="left", padx=(3, 0))

    def values(self) -> dict:
        out = {}
        for dest, (kind, a, w) in self.fields.items():
            out[dest] = w.get("1.0", "end").strip() if kind == "lines" else w.get()
        return out

    def build_cmd(self):
        """The command for the current form, and a list of needed boxes that are empty."""
        job = self.job
        cmd = [sys.executable, "-u", str(HERE / f"{job['tool']}.py")]
        if job["sub"]:
            cmd.append(job["sub"])
        missing, positional, options = [], [], []
        for dest, (kind, a, w) in self.fields.items():
            if kind == "flag":
                if w.get():
                    options.append(a.option_strings[0] if len(a.option_strings) == 1 else max(a.option_strings, key=len))
                continue
            raw = w.get("1.0", "end") if kind == "lines" else w.get()
            items = [s.strip() for s in raw.splitlines() if s.strip()] if kind == "lines" else [raw.strip()]
            items = [s for s in items if s]
            if not items:
                if is_needed(a):
                    missing.append(title_of(a))
                continue
            if not a.option_strings:
                positional.extend(items)
                continue
            if kind != "lines" and items[0] == default_text(a):
                continue  # same as the tool's own default: leave it out
            flag = max(a.option_strings, key=len)
            if isinstance(a, argparse._AppendAction) or a.nargs not in ("*", "+"):
                for s in items:
                    options += [flag, s]
            else:
                options += [flag, *items]
        return cmd + positional + options, missing

    def update_cmd(self):
        if not self.job:
            return
        cmd, _ = self.build_cmd()
        shown = ["python"] + cmd[2:]
        shown[1] = Path(shown[1]).name
        self.cmd_var.set(subprocess.list2cmdline(shown) if WINDOWS else shlex.join(shown))

    def clear_form(self):
        for kind, a, w in self.fields.values():
            if kind == "lines":
                w.delete("1.0", "end")
            elif kind == "flag":
                w.set(False)
            else:
                w.set(default_text(a))
        self.update_cmd()

    def job_key(self) -> str:
        return f"{self.job['tool']}:{self.job['sub'] or ''}" if self.job else ""

    def copy_cmd(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.cmd_var.get())
        self.status.set("Command copied.")

    # ---------------- running ----------------

    def run(self):
        if not self.job or self.proc is not None:
            return
        cmd, missing = self.build_cmd()
        if missing:
            messagebox.showwarning("Fill these in first", "These boxes are needed:\n\n" + "\n".join(missing),
                                   parent=self.root)
            return
        if self.job["heavy"]:
            temp = f"It is at {self.temp} °C right now. " if self.temp is not None else ""
            guard = (f"It will be stopped automatically if the card goes over {self.guard_limit.get()} °C. "
                     if self.guard_on.get() else "The temperature stop is OFF. ")
            if not messagebox.askyesno(
                    "This works the graphics card",
                    f"\"{self.job['name']}\" loads a model onto the graphics card and works it hard, "
                    f"maybe for a long time.\n\n{temp}{guard}\n\nKeep the laptop plugged in, on a hard surface, "
                    "with the vents clear.\n\nStart it now?", parent=self.root):
                self.status.set("Not started.")
                return
        self.save_form()
        self.write(f"\n> {self.cmd_var.get()}\n", "me")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        kw = dict(cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        if WINDOWS:
            kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(cmd, **kw)
            self.stopped = False
        except OSError as exc:
            self.write(f"Could not start: {exc}\n", "bad")
            return
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status.set(f"Running: {self.job['name']}...")
        threading.Thread(target=self.read_output, args=(self.proc,), daemon=True).start()

    def read_output(self, proc):
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            self.out_q.put(("text", dec.decode(chunk)))
        self.out_q.put(("text", dec.decode(b"", final=True)))
        self.out_q.put(("done", proc.wait()))

    def stop(self, why: str | None = None):
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self.stopped = True
        self.write(f"\n{why or 'Stopping...'}\n", "bad")
        try:
            if WINDOWS:  # the whole family: tools can start helper programs
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.killpg(proc.pid, signal.SIGTERM)
        except Exception:  # noqa: BLE001
            proc.kill()

    def pump(self):
        try:
            while True:
                kind, data = self.out_q.get_nowait()
                if kind == "text":
                    self.write_stream(data)
                elif kind == "gpu":
                    self.gpu_seen(*data)
                elif kind == "gpu_text":
                    self.gpu_status.set(data)
                else:
                    self.finished(data)
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    def finished(self, code):
        self.proc = None
        self.stop_btn.configure(state="disabled")
        self.run_btn.configure(state="normal" if self.job else "disabled")
        if self.stopped:
            self.write("\nStopped.\n", "bad")
            self.status.set("Stopped.")
        elif code == 0:
            self.write("\nDone.\n", "me")
            self.status.set("Finished.")
        else:
            self.write(f"\nIt stopped with an error (code {code}). The reason is in the lines above.\n", "bad")
            self.status.set("Stopped with an error.")

    # ---------------- output box ----------------

    def write(self, text: str, tag: str | None = None):
        self.log.configure(state="normal")
        self.log.insert("end", text, tag or ())
        self.log.see("end")
        self.log.configure(state="disabled")

    def write_stream(self, text: str):
        """Progress bars rewrite their line with \\r; show only the latest version of that line."""
        self.log.configure(state="normal")
        parts = text.replace("\r\n", "\n").split("\r")
        for i, part in enumerate(parts):
            if i > 0:
                self.log.delete("end-1c linestart", "end-1c")
            self.log.insert("end", part)
        self.log.see("end")
        self.log.configure(state="disabled")

    # ---------------- graphics card ----------------

    def watch_gpu(self):
        exe = shutil.which("nvidia-smi")
        if not exe:
            self.out_q.put(("gpu_text", "Graphics card: no NVIDIA card found"))
            return
        flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
        while True:
            try:
                r = subprocess.run([exe, "--query-gpu=temperature.gpu,utilization.gpu",
                                    "--format=csv,noheader,nounits"],
                                   capture_output=True, text=True, timeout=10, creationflags=flags)
                t, use = [int(x) for x in r.stdout.strip().splitlines()[0].split(",")]
                self.out_q.put(("gpu", (t, use)))
            except Exception:  # noqa: BLE001
                self.out_q.put(("gpu_text", "Graphics card: can't read temperature"))
            threading.Event().wait(5)

    def gpu_seen(self, t: int, use: int):
        self.temp = t
        self.gpu_status.set(f"Graphics card: {t} °C, {use}% busy")
        try:
            limit = int(self.guard_limit.get())
        except ValueError:
            limit = 85
        if self.proc is not None and self.guard_on.get() and t > limit:
            self.stop(f"The graphics card reached {t} °C (limit {limit} °C), so the job was stopped to protect it.")
            messagebox.showwarning("Stopped to protect the graphics card",
                                   f"The card reached {t} °C, over your limit of {limit} °C, so the job was stopped.\n\n"
                                   "Let it cool down and check the vents aren't blocked before starting again.",
                                   parent=self.root)

    # ---------------- help windows ----------------

    def show_text(self, title: str, text: str):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("820x640")
        box = tk.Text(win, wrap="word", font=("Consolas", 10), padx=10, pady=10)
        bar = ttk.Scrollbar(win, orient="vertical", command=box.yview)
        box.configure(yscrollcommand=bar.set)
        box.insert("1.0", text.strip() + "\n")
        box.configure(state="disabled")
        box.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")

    def show_doc(self):
        if self.job:
            self.show_text(f"How this works: {self.job['name']}", self.job["doc"] or "No notes for this tool.")

    def show_steps(self):
        f = HERE / "STEPS.txt"
        self.show_text("STEPS.txt", f.read_text(encoding="utf-8") if f.exists() else "STEPS.txt isn't in this folder.")

    # ---------------- remembering ----------------

    def read_settings(self) -> dict:
        try:
            return json.loads(SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_form(self):
        if self.job:
            self.settings[self.job_key()] = self.values()
            self.settings["_last_job"] = self.job["name"]
        self.settings["_guard_on"] = bool(self.guard_on.get())
        try:
            self.settings["_guard_limit"] = int(self.guard_limit.get())
        except ValueError:
            pass
        try:
            SETTINGS.write_text(json.dumps(self.settings, indent=1), encoding="utf-8")
        except OSError:
            pass

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            if not messagebox.askyesno("A job is running", "A job is still running. Stop it and close?",
                                       parent=self.root):
                return
            self.stop()
        self.save_form()
        self.root.destroy()

    def wheel(self, e):
        widget = self.root.winfo_containing(e.x_root, e.y_root)
        if widget is not None and str(widget).startswith(str(self.canvas)):
            self.canvas.yview_scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1), "units")


def open_path(p: Path):
    if WINDOWS:
        os.startfile(p)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p)])


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
