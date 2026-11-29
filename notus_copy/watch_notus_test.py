"""Watch the copy of Notus file memories by meaning and find them again.

Runs ONLY: the copy of Notus, Language (to read the words) and Shared
Representation (to keep names). No other part of Mercy. Uses a brand-new
empty memory file in a temporary folder, never Mercy's real memory or the backup.

Everything is printed: every message between them, what each memory is
filed under, and for every question how close every memory came.
"""

import os
import sys
import time

import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
# The copy of Notus: next to this file (on GitHub), or in code/ (on the Mac).
COPY = HERE if os.path.exists(os.path.join(HERE, "notus_meaning.py")) else os.path.join(HERE, "code")
# The rest of Mercy's code (Language, Shared Representation, thalamus).
MONDAY = os.environ.get("MERCY_CODE") or (
    os.path.dirname(HERE) if os.path.exists(os.path.join(os.path.dirname(HERE), "thalamus.py"))
    else os.path.join(os.path.dirname(HERE), "Monday"))
WORK = tempfile.mkdtemp(prefix="notus_watch_")

os.makedirs(WORK, exist_ok=True)
for leftover in ("notus.sqlite3", "notus.sqlite3-wal", "notus.sqlite3-shm", "shared_representation.json"):
    try:
        os.remove(os.path.join(WORK, leftover))
    except FileNotFoundError:
        pass
os.environ["MERCY_RUNTIME_DIR"] = WORK
sys.path.insert(0, COPY)      # the copy of Notus comes first
sys.path.insert(1, MONDAY)    # Language, Shared Representation, thalamus

from thalamus import Thalamus
import direct_notus
from direct_notus import DirectNotusProcess
from language_generation import LanguageGenerator
from shared_representation import SharedRepresentationSystem
from lexicon.oewn_offline import get_wordnet

wn = get_wordnet()
LINE = "-" * 78


def words_for(key):
    if key.startswith("c:"):
        return "(a name)"
    try:
        return "/".join(str(x) for x in wn.synset(key[2:]).lemmas()[:3])
    except Exception:
        return key


print(LINE)
print("WHAT IS RUNNING")
print("  Notus from:   ", direct_notus.__file__)
print("  Language from:", sys.modules["language_generation"].__file__)
print("  Memory file:  ", os.path.join(WORK, "notus.sqlite3"), "(new, empty)")
print(LINE)

thalamus = Thalamus()
real_send = thalamus.send_message


def shown_send(destination, msg_type, content=None, source="thalamus", *args, **kwargs):
    what = ""
    if isinstance(content, dict):
        what = content.get("text") or content.get("terms") or ""
    print(f"   [message] {source} -> {destination}: {msg_type} {what!r}"[:150])
    return real_send(destination, msg_type, content, source, *args, **kwargs)


thalamus.send_message = shown_send

notus = DirectNotusProcess(storage_path=os.path.join(WORK, "notus.sqlite3"), thalamus=thalamus)
lobes = {
    "notus": notus,
    "language": LanguageGenerator(thalamus=thalamus),
    "shared_representation": SharedRepresentationSystem(
        thalamus=thalamus, store_path=os.path.join(WORK, "shared_representation.json")),
}
for name, lobe in lobes.items():
    print(f"registering {name}:", thalamus.register_lobe(name, lobe).get("status"))
print("lobes on the thalamus:", sorted(thalamus.lobe_handlers))
print(LINE)

USER = "watch_test"
LINES = [
    "My puppy is called Rex.",
    "I love pizza.",
    "My car would not start this morning.",
    "I visited Boston last week.",
    "My sister works at a hospital.",
]
QUESTIONS = [
    "Do you remember my dog?",
    "What food do I like?",
    "What is wrong with my vehicle?",
    "Where did I travel?",
    "Who is Rex?",
    "Tell me about my family.",
    "How is the weather?",
]

print("SAVING MEMORIES")
ids = {}
for text in LINES:
    print(f"\nsave: {text!r}")
    result = notus._store({"content": text, "role": "user", "user_id": USER})
    ids[result["content"]["id"]] = text
    print("   saved as memory", result["content"]["id"])

print("\nwaiting for Notus to file them by meaning...")
deadline = time.time() + 60
while time.time() < deadline:
    with notus._lock:
        done = notus._connection.execute(
            "SELECT COUNT(*) FROM meanings_filed WHERE kind = 'memory'").fetchone()[0]
    if done >= len(LINES):
        break
    time.sleep(0.5)
print(f"filed: {done} of {len(LINES)}")
print(LINE)

print("WHAT EACH MEMORY IS FILED UNDER (strongest 8 meanings)")
with notus._lock:
    for memory_id, text in ids.items():
        rows = notus._connection.execute(
            "SELECT key, weight FROM meanings WHERE kind = 'memory' AND row_id = ? "
            "ORDER BY weight DESC LIMIT 8", (memory_id,)).fetchall()
        total = notus._connection.execute(
            "SELECT COUNT(*) FROM meanings WHERE kind = 'memory' AND row_id = ?", (memory_id,)).fetchone()[0]
        print(f"\n{text!r}  ({total} meanings in all)")
        for row in rows:
            print(f"   {row['weight']:.2f}  {words_for(row['key'])}")
print(LINE)

print("ASKING")
import notus_meaning
for question in QUESTIONS:
    print(f"\nask: {question!r}")
    words, _reading = notus._meaning_of(question)
    asked = notus_meaning.asked_about(words)
    print("   how close every memory comes:")
    for memory_id, text in ids.items():
        with notus._lock:
            filed = {r["key"]: r["weight"] for r in notus._connection.execute(
                "SELECT key, weight FROM meanings WHERE kind = 'memory' AND row_id = ?", (memory_id,))}
        print(f"      {notus_meaning.closeness(asked, filed):.2f}  {text}")
    found = notus.retrieve_memories(question, USER, limit=5)
    print("   Notus brings back:", [m["content"] for m in found] or "nothing")
print(LINE)
print("done. Nothing else was touched.")
os._exit(0)
