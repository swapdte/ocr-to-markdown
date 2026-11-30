#!/usr/bin/env python3
"""
v1.22.0 - OCR zu Markdown Konverter mit TUI-Dateiauswahl
 
Verwendet ein LLM (via koboldcpp mit OpenAI-kompatibler API) um
Bilddateien und PDFs zu OCR-lesen und als Markdown mit
Tabellen-Formatierung auszugeben.
Der OCR-Text wird nachbearbeitet für bessere Formatierung und Rechtschreibung.
 
Funktionen:
- Unterstützt PNG, JPG, JPEG und PDF Dateien
- Alle Modelle verarbeiten PNG-Bilder (PDFs werden zu PNG konvertiert)
- PDFs werden zu PNG konvertiert und seitenweise verarbeitet
- Modell-spezifische Konfigurationen (Temperatur, Top-P, Repeat Penalty, Max Tokens)
- System-Prompt für OCR-Modelle
- Automatische Seiten-Erkennung bei PDFs (via pdftoppm)
- Automatische Spracherkennung (Deutsch, Englisch, Französisch, Spanisch)
- Markdown-Formatierung mit Tabellen, Listen, Fett/Kursiv
- Nachbearbeitung: Rechtschreibung und Formatierung werden verbessert
- OCR-Text wird bei PDF-Input auch in die Quell-PDF eingefügt
- TUI-Dateiauswahl mit questionary
- Fortschrittsanzeige mit rich
- Temporäre OCR-Dateien werden automatisch gelöscht
- HTML-zu-Markdown Tabellenkonvertierung in .md Dateien (-t Flag)
- Frontmatter mit UUID in jeder erstellten .md Datei
- koboldcpp läuft lokal mit OpenAI-kompatibler API (http://localhost:5001/v1),
  lädt Modelle automatisch und entlädt sie nach 600s Inaktivität
- Echtzeit-Streaming mit Wächter: bricht Inferenz bei 30x Zeichenwiederholung
  automatisch via /api/extra/abort ab und setzt die nächste Seite fort
- Wiederholungsschleifen über Zeilen hinweg (z.B. '---' auf vielen neuen Zeilen)
  werden nach 20 gleichen Symbolen erkannt und aus dem Text entfernt
- Optionale Markdown-Formatierung mit rumdl ("rumdl fmt"), inklusive einer
  .rumdl.toml im Arbeitsverzeichnis
"""

import base64
import io
import json
import re
import subprocess
import sys
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

# OCR und PDF-Verarbeitung
import pymupdf

# TUI und Progress-Anzeige
import questionary
from PIL import Image
from questionary import Style
from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn

# Konsolenausgabe mit Rich
console = Console()

# Erlaubte Dateiformate
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".pdf"}

# Maximale Bildgröße - nur resize wenn größer
MAX_IMAGE_SIZE = 1024

# Minimale Zeilenlänge - kürzere Zeilen werden ignoriert
# Werte von 2 aufwärts: 2 erlaubt kurze Tabellenzellen, aber filtert Rauschen
MIN_LINE_LENGTH = 2

# Minimale DPI für PDF-Rendering (bessere Qualität bei gefalteten Seiten)
MIN_PDF_DPI = 50

# koboldcpp Konfiguration
# koboldcpp läuft lokal mit OpenAI-kompatibler API, lädt Modelle automatisch
# und entlädt sie nach 600s Inaktivität
KOBOLDCPP_API_BASE = "http://localhost:5001/v1"
KOBOLDCPP_SEED = 3502  # Seed für reproduzierbare Ergebnisse

# Maximale aufeinanderfolgende Zeichenwiederholungen vor Abbruch (Wächter gegen Repetition-Loops)
MAX_CONSECUTIVE_REPEAT = 30
MAX_DIVIDER_REPEAT = 80  # Erlaubt Markdown-Trennzeilen wie '---' bis zu 80 Zeichen
# Dasselbe Symbol über Zeilen/Leerraum hinweg (z.B. "---\n---\n---"): nach 20 Wiederholungen abbrechen
MAX_REPEATED_SYMBOL = 20
# Maximaler Leerraum zwischen zwei Wiederholungen, damit sie noch als Kette gelten
MAX_REPEAT_GAP = 4

# Bevorzugte OCR-Modelle in Prioritätsreihenfolge
# Das erste verfügbare Modell aus dieser Liste wird verwendet
MODEL_PREFERENCES = [
    "nanonets-ocr-s",
    "allenai/olmocr-2-7b",
    "gemma-4-e4b-it",
    "gemma-4-e2b-it",
    "qwen3.5-9b",
]

# Alle Modelle verarbeiten PNG-Bilder (PDFs werden zu PNG konvertiert)

# Modell-spezifische Prompts
# (nanonets-ocr-s nutzt den generischen OCR_PROMPT, keine Sondereinstellung nötig)
MODEL_PROMPTS = {
}

# Modell-spezifische Konfigurationen (Sampler-Parameter für koboldcpp)
# Werte aus der Nanonets-OCR-s Empfehlung (ocr.preset.json), übersetzt auf OpenAI-Namen
MODEL_CONFIGS = {
    "nanonets-ocr-s": {
        "temperature": 0,
        "repetition_penalty": 1.05,
        "min_p": 0,
        "top_p": 1,
        "top_k": -1,  # -1 = deaktiviert
        "seed": KOBOLDCPP_SEED,
        "max_tokens": 4096,
    },
}

# Wörter für automatische Spracherkennung
LANGUAGE_PATTERNS = {
    "Deutsch": [
        "der",
        "die",
        "das",
        "und",
        "ist",
        "ein",
        "eine",
        "nicht",
        "auf",
        "für",
        "mit",
        "von",
        "zu",
        "als",
        "auch",
        "sich",
        "bei",
        "nach",
        "aus",
        "oder",
    ],
    "Englisch": [
        "the",
        "and",
        "is",
        "of",
        "to",
        "a",
        "in",
        "that",
        "it",
        "for",
        "was",
        "on",
        "are",
        "with",
        "as",
        "this",
        "be",
        "at",
        "by",
        "from",
    ],
    "Französisch": [
        "le",
        "la",
        "les",
        "de",
        "du",
        "et",
        "est",
        "en",
        "que",
        "qui",
        "dans",
        "ce",
        "il",
        "pas",
        "ne",
        "sur",
        "se",
        "plus",
        "par",
        "au",
    ],
    "Spanisch": [
        "el",
        "la",
        "los",
        "de",
        "en",
        "que",
        "y",
        "es",
        "un",
        "una",
        "por",
        "con",
        "no",
        "para",
        "al",
        "del",
        "se",
        "lo",
        "su",
        "mas",
    ],
}

# Prompt-Artefakte die aus der OCR-Ausgabe gefiltert werden
PROMPT_ARTEFACTS = [
    "keine wiederholungen",
    "keine erfundenen",
    "erste zeile:",
    "sprache:",
    "regeln:",
    "formatiere als",
    "nutze markdown",
    "ocr:",
    "extrahiere den",
    "sichtbaren text",
    "format als",
    "inline-html-tabelle",
    "zusammenfassung:",
    "erklärung:",
    "hier ist der text:",
    "hier ist der erkannte",
    "extrahierter text:",
    "gesamtinhalt:",
    "nichts anderes",
    "ausgabe:",
    "absoluten grundregeln",
    "tabellen-regeln",
    "ocr-scanner",
    "erkannter inhalt",
    "ich habe den text",
    "der folgende text wurde",
    "das bild zeigt",
    "ich erkenne folgenden",
]

# System-Prompt für OCR-Modelle
SYSTEM_PROMPT = "You are a precise OCR engine."

# Prompt für OCR von Dokumentenseiten
OCR_PROMPT = "Extract the text from the above document as if you were reading it naturally. Return the all text and tables in markdown format."

# Fallback-Prompt für schwierige Fälle
FALLBACK_PROMPT = """Gib den gesamten sichtbaren Text aus. Keine Formatierung."""

# Prompt für die Nachbearbeitung des OCR-Textes
REFINEMENT_PROMPT = """Du bist ein Lektor. Verbessere den folgenden OCR-Text.

DEINE AUFGABE:
1. Korrigiere Rechtschreib- und Tippfehler die durch die OCR entstanden sind
2. Verbessere die Markdown-Formatierung: Überschriften, Listen, Fettdruck, Kursiv
3. Sorge für konsistente Formatierung im gesamten Dokument
4. Formatiere ALLE Tabellen als Markdown-Tabellen mit | Spalte | Format und korrekter Trennzeile |---|---|
5. Ändere keinen Inhalt, keine Wörter und keine Zahlen - nur Korrekturen die eindeutig OCR-Fehler sind
6. Erhalte die Tabellenstruktur: gleiche Anzahl Spalten pro Zeile, keine Zeile weglassen
7. Wandle alle HTML-Tabellen (<table>, <tr>, <td>, <th>, <thead>, <tbody>) in Markdown-Tabellen um
8. VERBOTEN: Keine HTML-Tabellen in der Ausgabe. Verwende ausschließlich Markdown-Syntax mit Pipe-Zeichen (|)

AUSGABE: Nur den verbesserten Text. Keine Kommentare, keine Erklärung was du geändert hast."""

# Modell für die Tabellenkonvertierung (-t Flag)
TABLE_CONVERSION_MODEL = "qwen3.5-9b"

# Prompt für die HTML-zu-Markdown Tabellenkonvertierung
HTML_TO_MD_TABLE_PROMPT = """Wandle alle HTML-Tabellen in dem folgenden Text in Markdown-Tabellen um.

Regeln:
1. Ersetze alle HTML-Tabellen (<table>, <tr>, <td>, <th>, <thead>, <tbody>) durch Markdown-Tabellen mit | Spalte | Format
2. Trennzeile nach der Kopfzeile: |---|---|---| (mindestens 3 Bindestriche pro Spalte)
3. Jede Tabellenzeile muss die gleiche Anzahl Spalten haben
4. Gib den GESAMTEN Text zurück - nicht nur die Tabellen
5. Ändere nichts am restlichen Text ausserhalb der Tabellen
6. Keine ```markdown oder ``` Code-Block-Auszeichnung um die Ausgabe
7. VERBOTEN: Keine HTML-Tags für Tabellen in der Ausgabe

AUSGABE: Den gesamten Text mit allen Tabellen als Markdown formatiert. Keine Kommentare, keine Erklärung."""

# Frontmatter-Template für erstellte .md Dateien
FRONTMATTER_TEMPLATE = """---
id: {uuid}
title: {title}
tags:
  - {tags}
pinned: false
created: {created}
modified: {modified}
---\n"""


def generate_frontmatter(title: str, tag: str = "ocr") -> str:
    """Erstelle Frontmatter-Block mit UUID und Zeitstempel.

    Args:
        title: Der Titel der Datei (wird auch als Überschrift verwendet).
        tag: Der Tag für die Datei (Standard: "ocr").

    Returns:
        Der formatierte Frontmatter-String.
    """
    now = datetime.now().astimezone().isoformat()
    return FRONTMATTER_TEMPLATE.format(
        uuid=str(uuid.uuid4()),
        title=title,
        tags=tag,
        created=now,
        modified=now,
    )


def get_files_in_directory(directory: Path) -> list[Path]:
    """Sammle alle unterstützten Dateien im Verzeichnis.

    Args:
        directory: Das zu durchsuchende Verzeichnis.

    Returns:
        Liste mit Path-Objekten für alle unterstützten Bild/PDF-Dateien.
    """
    # Alle Dateien im Verzeichnis einsammeln, sortiert nach Namen
    files = []
    for f in sorted(directory.iterdir()):
        # Nur reguläre Dateien mit erlaubter Endung berücksichtigen
        if f.is_file() and f.suffix.lower() in ALLOWED_EXTENSIONS:
            files.append(f)
    return files


def select_file(start_dir: Path) -> Path | None:
    """Zeige TUI zur Dateiauswahl und gib gewählten Pfad zurück.

    Zeigt eine interaktive TUI mit Fragezeichen-Bibliothek, die es dem Benutzer
    erlaubt, durch Verzeichnisse zu navigieren und eine Datei auszuwählen.

    Args:
        start_dir: Das Startverzeichnis für die Dateiauswahl.

    Returns:
        Der ausgewählte Dateipfad oder None wenn abgebrochen.
    """
    # Benutzerdefinierter Stil für questionary
    custom_style = Style(
        [
            ("qmark", "fg:cyan bold"),
            ("question", "fg:white bold"),
            ("answer", "fg:green bold"),
            ("pointer", "fg:cyan bold"),
            ("highlighted", "fg:cyan bold"),
            ("selected", "fg:green"),
            ("separator", "fg:gray"),
            ("instruction", "fg:gray"),
            ("text", "fg:white"),
        ]
    )

    files = get_files_in_directory(start_dir)

    # Wenn keine Dateien: Ordner-Navigation anbieten
    if not files:
        subdirs = sorted([d for d in start_dir.iterdir() if d.is_dir()])
        if subdirs:
            subdir = questionary.select(
                "Keine Dateien gefunden. Wähle einen Unterordner:",
                choices=[str(d.name) for d in subdirs] + ["[..] Übergeordnet"],
                style=custom_style,
            ).ask()

            if subdir is None:
                return None

            if subdir == "[..] Übergeordnet":
                return select_file(start_dir.parent)
            return select_file(start_dir / subdir)
        else:
            console.print("[red]Keine Dateien gefunden![/red]")
            return None

    # Dateiliste mit Größenangabe erstellen
    file_choices = []
    for f in files:
        size = f.stat().st_size
        if size < 1024:
            size_str = f"{size} B"
        elif size < 1024 * 1024:
            size_str = f"{size / 1024:.1f} KB"
        else:
            size_str = f"{size / (1024 * 1024):.1f} MB"

        file_choices.append(
            {"name": f.name, "display": f"{f.name} ({size_str})", "path": f}
        )

    choices = [fc["display"] for fc in file_choices] + ["[Ordner wechseln]"]

    selected = questionary.select(
        "Wähle eine Datei:",
        choices=choices,
        style=custom_style,
    ).ask()

    # Ordner wechseln oder abbrechen
    if selected is None or selected == "[Ordner wechseln]":
        subdirs = sorted([d for d in start_dir.iterdir() if d.is_dir()])
        if subdirs:
            subdir = questionary.select(
                "Wähle einen Ordner:",
                choices=[str(d.name) for d in subdirs] + ["[..] Übergeordnet"],
                style=custom_style,
            ).ask()

            if subdir is None:
                return None

            if subdir == "[..] Übergeordnet":
                return select_file(start_dir.parent)
            return select_file(start_dir / subdir)
        # Keine Subdirs: zum Parent gehen wenn möglich
        if start_dir.parent != start_dir:
            return select_file(start_dir.parent)
        return None

    # Richtige Datei aus Mapping finden
    for fc in file_choices:
        if fc["display"] == selected:
            return fc["path"]

    return None


def resize_if_needed(image_bytes: bytes, max_size: int = MAX_IMAGE_SIZE) -> bytes:
    """Resize Bild nur wenn es größer als max_size ist.

    Reduziert die Bildgröße für eine schnellere OCR-Verarbeitung,
    aber nur wenn es wirklich nötig ist. Beibehaltung der Seitenverhältnisse.

    Args:
        image_bytes: Die Bilddaten als Bytes.
        max_size: Maximale Breite/Höhe in Pixel.

    Returns:
        Die (möglichst unveränderten) Bilddaten als Bytes.
    """
    img = Image.open(io.BytesIO(image_bytes))

    # Kein resize nötig
    if img.width <= max_size and img.height <= max_size:
        return image_bytes

    # RGBA zu RGB konvertieren (weisser Hintergrund)
    if img.mode == "RGBA":
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.split()[3])
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    # Proportionales resize
    img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

    # Als PNG zurückgeben
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def render_pdf_page(
    page, max_size: int = MAX_IMAGE_SIZE, min_dpi: int = MIN_PDF_DPI
) -> bytes:
    """Rendere PDF-Seite mit mindestens min_dpi für bessere Qualität.

    Diese Funktion wird aktuell nicht verwendet (pdftoppm wird bevorzugt),
    aber ist für zukünftige Erweiterungen verfügbar.

    Args:
        page: Die PyMuPDF-Seite.
        max_size: Maximale Ausgabegröße in Pixel.
        min_dpi: Minimale DPI für das Rendering.

    Returns:
        Die gerenderte Seite als PNG-Bytes.
    """
    rect = page.rect
    pdf_dpi = 72  # PDF Standard-DPI

    # Mindestens min_dpi erreichen
    min_scale = min_dpi / pdf_dpi

    # Maximale Größe nicht überschreiten
    if rect.width * min_scale > max_size or rect.height * min_scale > max_size:
        # Scale begrenzen auf max_size
        scale = min(max_size / rect.width, max_size / rect.height)
    else:
        # Mindest-DPI verwenden
        scale = min_scale

    mat = pymupdf.Matrix(scale, scale)
    pix = page.get_pixmap(matrix=mat)
    return pix.tobytes("png")


def has_table_structure(text: str) -> bool:
    """Prüfe ob Text Tabellen-Struktur enthält (Pipe-Zeichen oder Tabulatoren).

    Wird verwendet um zu erkennen, ob das OCR-Ergebnis potenzielle Tabellen
    enthält. Mehrere Zeilen mit | oder Tabs gelten als Indikator.

    Args:
        text: Der zu prüfende Text.

    Returns:
        True wenn der Text Tabellen-Struktur enthält.
    """
    lines = text.strip().split("\n")

    table_line_count = 0
    for line in lines:
        # Pipe-Zeichen für Markdown-Tabellen
        if line.count("|") >= 2 or line.count("\t") >= 2:
            table_line_count += 1

    # Tabelle wahrscheinlich wenn mehrere Zeilen mit Tabellen-Struktur
    return table_line_count >= 2


def detect_language(text: str) -> str:
    """Erkenne Sprache automatisch anhand häufiger Wörter.

    Vergleicht den Text mit bekannten Wörtern verschiedener Sprachen
    und gibt die wahrscheinlichste Sprache zurück.

    Args:
        text: Der zu analysierende Text.

    Returns:
        Der Name der erkannten Sprache oder "Unbekannt".
    """
    # Text in Kleinbuchstaben umwandeln, mit Leerzeichen umschlossen
    # um Ganz-Wort-Treffer zu ermöglichen (keine Teilwörter)
    text_lower = f" {text.lower()} "

    # Punkte für jede Sprache berechnen: wie viele typische Wörter gefunden
    scores = {}
    for lang, words in LANGUAGE_PATTERNS.items():
        score = 0
        for word in words:
            if f" {word} " in text_lower:
                score += 1
        scores[lang] = score

    # Sprache mit höchstem Score zurückgeben
    if scores:
        best_lang = max(scores, key=lambda k: scores[k])
        if scores[best_lang] > 0:
            return best_lang

    return "Unbekannt"


def clean_ocr_output(text: str) -> str:
    """Entferne Prompt-Artefakte aus der OCR-Ausgabe.

    Der OCR-LLM kann manchmal Teile des Prompts in die Ausgabe
    einfügen. Diese Funktion filtert solche unerwünschten
    Textbausteine heraus.

    Args:
        text: Der rohe OCR-Text.

    Returns:
        Der bereinigte Text ohne Prompt-Artefakte.
    """
    lines = text.split("\n")
    cleaned = []

    for line in lines:
        keep = True
        line_lower = line.lower().strip()

        # Leere Zeilen immer behalten
        if not line_lower:
            cleaned.append(line)
            continue

        # Prüfe ob Zeile ein Prompt-Artefakt enthält
        for artifact in PROMPT_ARTEFACTS:
            # Zeile nur entfernen wenn sie KURZ ist (wahrscheinlich Prompt-Rest)
            if artifact in line_lower and len(line_lower) < 80:
                keep = False
                break

        if keep:
            cleaned.append(line)

    return "\n".join(cleaned)


def remove_all_duplicates(text: str) -> str:
    """Entferne alle doppelten Zeilen im gesamten Dokument.

    Manchmal gibt der OCR-LLM Text mehrfach aus. Diese Funktion
    entfernt Duplikate und behält nur die erste Instanz.

    Args:
        text: Der zu bereinigende Text.

    Returns:
        Der Text ohne doppelte Zeilen.
    """
    lines = text.split("\n")
    seen = set()
    result = []

    for line in lines:
        stripped = line.strip()
        # Zeile hinzufügen wenn noch nicht gesehen (Leerzeilen immer behalten)
        if stripped not in seen or not stripped:
            seen.add(stripped)
            result.append(line)

    return "\n".join(result)


def filter_short_lines(text: str, min_length: int = MIN_LINE_LENGTH) -> str:
    """Entferne Zeilen mit weniger als min_length Zeichen.

    Sehr kurze Zeilen sind oft OCR-Fehler oder Artefakte.
    Diese Funktion filtert sie heraus.

    Args:
        text: Der zu bereinigende Text.
        min_length: Minimale Zeilenlänge die behalten wird.

    Returns:
        Der gefilterte Text.
    """
    lines = text.split("\n")
    filtered = []

    for line in lines:
        stripped = line.strip()
        # Behalte Zeilen die lang genug sind oder leer sind
        if len(stripped) >= min_length or not stripped:
            filtered.append(line)

    return "\n".join(filtered)


def _model_matches(preferred: str, model_id: str) -> bool:
    """Prüfe ob eine koboldcpp Modell-ID (Dateiname) zu einer Präferenz passt.

    koboldcpp meldet Modell-Dateinamen wie "nanonets-ocr.kcpps",
    die Präferenzen sind Modellnamen wie "nanonets-ocr-s".
    """
    p = preferred.lower().rsplit("/", 1)[-1]  # Pfadanteil entfernen
    i = model_id.lower()
    if p in i or i in p:
        return True
    # koboldcpp nutzt Dateinamen: "nanonets-ocr.kcpps" vs. "nanonets-ocr-s"
    i_stem = i.split(".")[0]  # Dateiendung entfernen
    p_stem = p.rsplit("-", 1)[0]  # letztes Segment der Präferenz abschneiden
    return bool(p_stem) and i_stem.startswith(p_stem)


def _model_config(model_name: str) -> dict | None:
    """Finde die Sampler-Konfiguration passend zur koboldcpp-Modell-ID.

    Die Schlüssel in MODEL_CONFIGS sind Präferenznamen (z.B. "nanonets-ocr-s"),
    koboldcpp liefert aber Dateinamen (z.B. "nanonets-ocr.kcpps").
    """
    for key, cfg in MODEL_CONFIGS.items():
        if _model_matches(key, model_name):
            return cfg
    return None


def resolve_model_id(preferred: str) -> str:
    """Suche die echte koboldcpp-Modell-ID (Dateiname) zu einer Präferenz.

    Args:
        preferred: Präferenzname (z.B. "qwen3.5-9b").

    Returns:
        Die echte Modell-ID aus /v1/models oder die Präferenz als Fallback.
    """
    try:
        req = urllib.request.Request(f"{KOBOLDCPP_API_BASE}/models")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        placeholders = {"inactive", "initial_model", "unload_model"}
        for m in data.get("data", []):
            mid = m.get("id")
            if mid in placeholders:
                continue
            if _model_matches(preferred, mid):
                return mid
    except (OSError, ValueError) as e:
        console.print(f"[dim]Modellauflösung fehlgeschlagen: {e}[/dim]")
    return preferred


def abort_generation() -> None:
    """Bricht die laufende Inferenz in koboldcpp sofort ab."""
    try:
        base = KOBOLDCPP_API_BASE.rsplit("/v1", 1)[0]
        req = urllib.request.Request(
            f"{base}/api/extra/abort",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5):
            pass
    except OSError as e:
        console.print(f"[dim]Abbruch fehlgeschlagen: {e}[/dim]")


def chat_completion(
    model_name: str,
    messages: list[dict],
    config: dict | None = None,
    image_bytes: bytes | None = None,
) -> str:
    """Sende eine Chat-Completion an koboldcpp (OpenAI-kompatible API).

    Nutzt Server-Sent Events (SSE) Streaming mit integrierter Schleifenerkennung:
    Wiederholt das Modell dasselbe Zeichen direkt hintereinander (30x) oder
    dasselbe Symbol über Zeilen/Leerraum hinweg (20x, z.B. "---\n---\n---"),
    wird die Inferenz über /api/extra/abort sofort abgebrochen, die
    Wiederholungen werden aus dem Text entfernt und der bereinigte Text
    zurückgegeben.

    Args:
        model_name: Modell-ID aus /v1/models (z.B. "nanonets-ocr.kcpps").
        messages: OpenAI-Nachrichtenliste [{"role": ..., "content": ...}].
        config: Sampler-Parameter (temperature, top_p, ...), optional.
        image_bytes: Optionales Bild (PNG/JPEG), wird als base64 image_url angehängt.

    Returns:
        Der Antworttext des Modells.

    Raises:
        Exception bei HTTP-Fehlern oder fehlendem Inhalt.
    """
    if image_bytes is not None:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        last = messages[-1]
        last = {
            **last,
            "content": [
                {"type": "text", "text": last["content"]},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
        messages = messages[:-1] + [last]

    body = {"model": model_name, "messages": messages, "stream": True}
    if config:
        body.update(config)

    req = urllib.request.Request(
        f"{KOBOLDCPP_API_BASE}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    accumulated: list[str] = []
    # Zähler für direkt aufeinanderfolgende identische Zeichen
    last_char = ""
    repeat_count = 0
    # Zähler für dasselbe Symbol über Leerraum/Zeilen hinweg (z.B. "---\n\n---\n\n---")
    last_symbol = ""
    symbol_count = 0
    symbol_start = 0
    symbol_had_gap = False
    whitespace_gap = 0
    aborted = False

    with urllib.request.urlopen(req, timeout=600) as resp:
        for line in resp:
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str.startswith("data:"):
                continue
            data_str = line_str[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
                choices = chunk.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                content = delta.get("content", "")
                if not content:
                    continue

                for ch in content:
                    accumulated.append(ch)
                    idx = len(accumulated) - 1

                    # Leerraum zählt nicht als Symbol, sondern als Lücke
                    if ch.isspace():
                        whitespace_gap += 1
                        continue

                    # Direkt aufeinanderfolgende identische Zeichen zählen
                    if ch == last_char:
                        repeat_count += 1
                    else:
                        last_char = ch
                        repeat_count = 1

                    # Dasselbe Symbol über Leerraum hinweg zählen
                    if ch == last_symbol and whitespace_gap <= MAX_REPEAT_GAP:
                        symbol_count += 1
                        if whitespace_gap > 0:
                            symbol_had_gap = True
                    else:
                        last_symbol = ch
                        symbol_count = 1
                        symbol_start = idx
                        symbol_had_gap = False
                    whitespace_gap = 0

                    limit = MAX_DIVIDER_REPEAT if ch in ("-", "_", "=", "*") else MAX_CONSECUTIVE_REPEAT
                    loop_detected = repeat_count >= limit
                    if not loop_detected and symbol_had_gap and symbol_count >= MAX_REPEATED_SYMBOL:
                        loop_detected = True

                    if loop_detected:
                        console.print(
                            f"\n[yellow]Wiederholungsschleife erkannt (Symbol '{last_symbol}' {symbol_count}x). Breche Inferenz ab...[/yellow]"
                        )
                        aborted = True
                        abort_generation()
                        # Wiederholten Abschnitt (inkl. Leerraum) aus dem Text entfernen
                        del accumulated[symbol_start:]
                        break

                if aborted:
                    break
            except json.JSONDecodeError:
                continue

    return "".join(accumulated)


def select_ocr_model() -> str:
    """Wähle das beste verfügbare OCR-Modell.

    koboldcpp verwaltet den Modell-Lebenszyklus selbst (lädt bei Bedarf,
    entlädt nach 600 Sekunden Inaktivität); die Auswahl erfolgt über
    /v1/models. Wichtig: die echte koboldcpp-Modell-ID (Dateiname wie
    "nanonets-ocr.kcpps") wird zurückgegeben, damit koboldcpp das bereits
    geladene Modell weiterverwendet statt es bei jedem Request zu wechseln.

    Returns:
        Die echte koboldcpp-Modell-ID des ausgewählten Modells.
    """
    # Alle verfügbaren Modelle von koboldcpp abrufen
    try:
        req = urllib.request.Request(f"{KOBOLDCPP_API_BASE}/models")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        # Platzhalter-IDs von koboldcpp herausfiltern
        placeholders = {"inactive", "initial_model", "unload_model"}
        available = {
            m["id"] for m in data.get("data", []) if m.get("id") not in placeholders
        }
    except (OSError, ValueError) as e:
        console.print(f"[yellow]koboldcpp nicht erreichbar: {e}[/yellow]")
        return MODEL_PREFERENCES[0]

    selected = None
    # Bevorzugtes Modell in Prioritätsreihenfolge suchen
    for preferred in MODEL_PREFERENCES:
        for avail_id in available:
            if _model_matches(preferred, avail_id):
                selected = avail_id  # echte koboldcpp-ID verwenden
                break
        if selected:
            break

    # Fallback: letztes Modell aus der Liste (qwen3.5-9b)
    if not selected:
        selected = MODEL_PREFERENCES[-1]
        console.print(
            f"[yellow]Kein bevorzugtes Modell gefunden, nutze Fallback:[/yellow] {selected}"
        )
    else:
        console.print(f"[green]Modell gewählt:[/green] {selected}")

    return selected


def ocr_page_sync(image_bytes: bytes, page_num: int) -> tuple[str, str]:
    """OCR mit Markdown-Formatierung und Post-Processing.

    Führt die OCR auf einem Bild durch, formatiert das Ergebnis
    als sauberes Markdown und erkennt die Sprache.

    Args:
        image_bytes: Die Bilddaten als Bytes.
        page_num: Die Seitennummer (für Fortschrittsanzeige).

    Returns:
        Ein Tuple aus (erkannte_sprache, text_inhalt).
    """
    # Bild ggf. verkleinern für bessere OCR-Performance (liefert PNG-Bytes)
    processed = resize_if_needed(image_bytes)

    try:
        model_name = select_ocr_model()
        prompt = MODEL_PROMPTS.get(model_name, OCR_PROMPT)
        model_config = _model_config(model_name)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]

        # OCR mit Retry (max. 2 Versuche)
        text = None
        for attempt in range(2):
            try:
                text = chat_completion(model_name, messages, config=model_config, image_bytes=processed)
                break
            except Exception as e:
                if attempt == 0:
                    console.print(f"[yellow]Chat-Response-Error, retry... ({e})[/yellow]")
                    continue
                raise

        # Falls Ergebnis leer oder sehr kurz: Fallback-Prompt versuchen
        if not text or not text.strip() or len(text.strip()) < 10:
            fallback = MODEL_PROMPTS.get(model_name, FALLBACK_PROMPT)
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": fallback},
            ]
            text = chat_completion(model_name, messages, config=model_config, image_bytes=processed)

        # Post-Processing: Prompt-Artefakte entfernen, kurze Zeilen filtern,
        # Duplikate entfernen
        content = clean_ocr_output(text)
        content = filter_short_lines(content)
        content = remove_all_duplicates(content)

        # Sprache des erkannten Textes bestimmen
        language = detect_language(content)

        return language, content

    except (OSError, ValueError, KeyError, IndexError) as e:
        console.print(f"[red]Fehler bei OCR: {e}[/red]")
        return "Unbekannt", f"[Fehler: {e}]"


def convert_pdf_with_pdftoppm(pdf_path: Path) -> list[Path]:
    """Konvertiere PDF-Seiten mit pdftoppm zu PNG-Dateien.

    Verwendet das System-Tool pdftoppm um jede PDF-Seite in ein
    PNG-Bild umzuwandeln. Die Dateien werden im gleichen Verzeichnis
    wie die PDF erstellt mit dem Präfix "ocrpage-".

    Args:
        pdf_path: Pfad zur PDF-Datei.

    Returns:
        Liste mit Pfaden zu den erstellten PNG-Dateien.
    """
    # Verzeichnis der PDF-Datei als Arbeitsverzeichnis verwenden
    pdf_dir = pdf_path.parent

    # pdftoppm aufrufen: jede PDF-Seite wird als PNG gespeichert
    # Präfix "ocrpage" erzeugt zunächst Dateien wie ocrpage-1.png, ocrpage-2.png
    subprocess.run(
        ["pdftoppm", "-png", str(pdf_path), "ocrpage"],
        cwd=pdf_dir,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Erzeugte PNG-Dateien einsammeln und umbenennen
    # pdftoppm erzeugt keine führenden Nullen, daher manuell umbenennen:
    # ocrpage-1.png -> ocrpage-0001.png, ocrpage-2.png -> ocrpage-0002.png, ...
    png_files = sorted(pdf_dir.glob("ocrpage-*.png"))
    renamed_files = []
    for png_file in png_files:
        # Seitennummer aus dem Dateinamen extrahieren (z.B. "ocrpage-1.png" -> 1)
        page_num = int(png_file.stem.split("-")[1])
        # Neuen Dateinamen mit dreistelligem Suffix (z.B. "ocrpage-0001.png")
        new_name = png_file.parent / f"ocrpage-{page_num:04d}.png"
        png_file.rename(new_name)
        renamed_files.append(new_name)

    renamed_files.sort()
    return renamed_files


def cleanup_ocr_pages(directory: Path) -> None:
    """Lösche alle temporären ocrpage-*.png Dateien im Verzeichnis.

    Nach erfolgreicher OCR-Verarbeitung eines PDFs werden die
    temporären Bilddateien gelöscht um das Verzeichnis sauber
    zu halten.

    Args:
        directory: Das Verzeichnis in dem die Dateien gelöscht werden sollen.
    """
    # Alle temporären ocrpage-Dateien im Verzeichnis finden
    ocr_files = list(directory.glob("ocrpage-*.png"))
    for ocr_file in ocr_files:
        ocr_file.unlink()
        console.print(f"[dim]Gelöscht: {ocr_file.name}[/dim]")


def process_pdf(pdf_path: Path) -> tuple[str, str]:
    """Verarbeite ein PDF - konvertiere zu PNG und verarbeite seitenweise.

    Konvertiert das PDF zu PNG-Seiten mit pdftoppm und führt
    auf jeder Seite einzeln die OCR durch.

    Args:
        pdf_path: Pfad zur PDF-Datei.

    Returns:
        Ein Tuple aus (erkannte_sprache, gesamter_text_inhalt).
    """
    return process_pdf_with_pdftoppm(pdf_path)


def process_pdf_with_pdftoppm(pdf_path: Path) -> tuple[str, str]:
    """Verarbeite alle Seiten eines PDFs einzeln mit pdftoppm.

    Konvertiert das PDF zunächst zu PNG-Seiten, führt dann auf
    jeder Seite einzeln die OCR durch und fügt die Ergebnisse
    zusammen. Jede Seite wird mit einer Markierung versehen.

    Args:
        pdf_path: Pfad zur PDF-Datei.

    Returns:
        Ein Tuple aus (erkannte_sprache, gesamter_text_inhalt).
    """
    # PDF zu PNG-Seiten konvertieren
    png_files = convert_pdf_with_pdftoppm(pdf_path)
    total_pages = len(png_files)

    all_content = []
    detected_language = "Unbekannt"

    # Fortschrittsanzeige mit rich
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("", total=total_pages)

        for page_num, png_file in enumerate(png_files):
            progress.update(
                task, description=f"[cyan]Seite {page_num + 1}/{total_pages}[/cyan]"
            )

            img_bytes = png_file.read_bytes()

            progress.update(
                task,
                description=f"[yellow]Seite {page_num + 1}: OCR läuft...[/yellow]",
            )

            language, content = ocr_page_sync(img_bytes, page_num + 1)

            # Erste erkannte Sprache merken
            if page_num == 0:
                detected_language = language

            # Seiten-Outline als Markdown-Überschrift einfügen
            all_content.append(f"\n\n# Seite {page_num + 1}\n\n{content}")
            progress.advance(task)
            progress.update(
                task, description=f"[green]Seite {page_num + 1} fertig[/green]"
            )

    # Lösche temporäre ocrpage-*.png Dateien nach der Verarbeitung
    cleanup_ocr_pages(pdf_path.parent)

    return detected_language, "".join(all_content)


def process_image_file(image_path: Path) -> tuple[str, str]:
    """Verarbeite eine einzelne Bilddatei.

    Führt OCR auf einer einzigen Bilddatei durch (PNG, JPG, JPEG).

    Args:
        image_path: Pfad zur Bilddatei.

    Returns:
        Ein Tuple aus (erkannte_sprache, text_inhalt).
    """
    # Bilddatei komplett in den Speicher laden
    image_bytes = image_path.read_bytes()

    # Fortschrittsanzeige während der OCR-Verarbeitung
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("[cyan]Verarbeite Bild...[/cyan]")
        progress.update(task, description="[yellow]OCR läuft...[/yellow]")

        language, content = ocr_page_sync(image_bytes, 1)

        progress.update(task, description="[green]Fertig[/green]")

    return language, content


def run_rumdl(md_path: Path) -> bool:
    """Formatiere eine Markdown-Datei mit rumdl, falls es installiert ist.

    rumdl ist eine optionale Abhängigkeit. Der Befehl läuft im Verzeichnis
    der Datei, damit eine dort liegende .rumdl.toml beachtet wird.

    Args:
        md_path: Pfad zur Markdown-Datei.

    Returns:
        True, wenn rumdl ausgeführt wurde, sonst False.
    """
    try:
        result = subprocess.run(
            ["rumdl", "fmt", str(md_path)],
            cwd=md_path.parent,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False

    if result.returncode != 0:
        console.print(
            f"[yellow]rumdl fmt fehlgeschlagen:[/yellow] {result.stderr.strip()}"
        )
    else:
        console.print("[green]Markdown mit rumdl formatiert.[/green]")
    return True


def strip_frontmatter(text: str) -> str:
    """Entferne den YAML-Frontmatter-Block am Anfang eines Markdown-Texts."""
    return re.sub(r"\A---\n.*?\n---\n\s*", "", text, count=1, flags=re.DOTALL)


def save_markdown(file_path: Path, language: str, content: str) -> Path:
    """Speichere Ergebnis als Markdown-Datei mit Frontmatter.

    Die Ausgabedatei wird im aktuellen Arbeitsverzeichnis erstellt,
    nicht im Verzeichnis der Quelldatei. Beginnt mit Frontmatter
    inklusive UUID, Titel und Zeitstempel.

    Args:
        file_path: Pfad zur Quelldatei (für den Namen und Titel).
        language: Erkannte Sprache (wird nur auf der Konsole angezeigt).
        content: Der OCR-Text als Markdown.

    Returns:
        Pfad zur erstellten Markdown-Datei.
    """
    output_name = f"{file_path.stem}-OCR.md"
    output_path = Path.cwd() / output_name

    title = file_path.stem
    frontmatter = generate_frontmatter(title)
    full_content = frontmatter + "\n" + content

    output_path.write_text(full_content, encoding="utf-8")

    return output_path


def refine_markdown(content: str) -> str:
    """Verbessere OCR-Text mit dem koboldcpp Modell.

    Sendet den OCR-Text an das Modell für Rechtschreibkorrektur
    und verbesserte Markdown-Formatierung.

    Args:
        content: Der rohe OCR-Text als Markdown.

    Returns:
        Der verbesserte Markdown-Text, oder der Originaltext bei Fehlern.
    """
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("[cyan]Verbessere Markdown-Formatierung...[/cyan]")

        try:
            model_name = select_ocr_model()
            messages = [{"role": "user", "content": REFINEMENT_PROMPT + "\n\n" + content}]
            refined = chat_completion(model_name, messages)

            # Post-Processing: Prompt-Artefakte entfernen
            refined = clean_ocr_output(refined)

            # Wenn das Ergebnis leer ist, Original zurückgeben
            if not refined.strip():
                progress.update(
                    task, description="[yellow]Kein Ergebnis, behalte Original[/yellow]"
                )
                return content

            progress.update(task, description="[green]Markdown verbessert[/green]")
            return refined

        except (OSError, ValueError, KeyError, IndexError) as e:
            progress.update(
                task, description=f"[red]Fehler bei Verbesserung: {e}[/red]"
            )
            console.print("[yellow]Behalte ursprünglichen OCR-Text.[/yellow]")
            return content


def insert_text_into_pdf(pdf_path: Path, markdown_text: str) -> None:
    """Füge OCR-Text als unsichtbare Textebene auf die entsprechenden PDF-Seiten ein.

    Verwendet PyMuPDF (pymupdf) mit Render-Modus 3 (unsichtbarer Text), um den
    erkannten OCR-Text als durchsuchbare Textebene über die jeweilige
    PDF-Seite zu legen. Der visuelle Inhalt der PDF bleibt unverändert,
    aber der Text wird auswählbar und durchsuchbar.

    Args:
        pdf_path: Pfad zur Quell-PDF-Datei (wird direkt modifiziert).
        markdown_text: Der OCR-Text mit Seiten-Überschriften ("# Seite N").
    """
    # Seiteninhalte aus dem kombinierten Markdown-Text extrahieren
    # Trenner-Format: "Seite N" als Überschrift beliebiger Ebene
    # (rumdl kann aus mehreren H1 z.B. H2 machen)
    pages_content = re.split(r"\n*#{1,6}\s+Seite \d+\n*", markdown_text)
    # Leere Einträge entfernen (z.B. Text vor dem ersten Trenner)
    pages_content = [p.strip() for p in pages_content if p.strip()]

    # PDF-Dokument öffnen
    doc = pymupdf.open(str(pdf_path))

    # Schriftgröße und Seitenrand festlegen
    fontsize = 9
    margin = 50
    # Zeilenabstand: Schriftgröße plus 2 Punkte Zwischenraum
    line_height = fontsize + 2

    # Für jede PDF-Seite den entsprechenden OCR-Text einfügen
    for page_idx in range(min(len(doc), len(pages_content))):
        page = doc[page_idx]
        page_text = pages_content[page_idx]

        # Seitenabmessungen der aktuellen PDF-Seite verwenden
        rect = page.rect
        # Maximale Y-Position bevor der untere Rand erreicht wird
        max_y = rect.height - margin

        # OCR-Text zeilenweise auf die Seite schreiben
        lines = page_text.split("\n")
        # Y-Position starten am oberen Rand plus Schriftgröße (Baseline)
        y = margin + fontsize

        for line in lines:
            # Seitenende erreicht: restliche Zeilen überspringen
            if y + line_height > max_y:
                break
            # Textzeile als unsichtbare Textebene einfügen (Modus 3)
            # "helv" = Helvetica, unterstützt Deutsch/Lateinisch inkl. Umlaute
            page.insert_text(
                (margin, y),
                line,
                fontname="helv",
                fontsize=fontsize,
                render_mode=3,
            )
            # Zur nächsten Zeile weiterrücken
            y += line_height

    # PDF inkrementell speichern (schneller, ändert nur den Anhang)
    doc.save(str(pdf_path), incremental=True, encryption=0)
    doc.close()


def get_markdown_files(directory: Path) -> list[Path]:
    """Sammle alle .md Dateien im Verzeichnis.

    Args:
        directory: Das zu durchsuchende Verzeichnis.

    Returns:
        Liste mit Path-Objekten für alle Markdown-Dateien.
    """
    files = []
    for f in sorted(directory.iterdir()):
        if f.is_file() and f.suffix.lower() == ".md":
            files.append(f)
    return files


def select_markdown_file(start_dir: Path) -> Path | None:
    """Zeige TUI zur Auswahl einer .md Datei und gib gewählten Pfad zurück.

    Listet alle Markdown-Dateien im Verzeichnis auf und erlaubt die Auswahl.
    Bietet Ordner-Navigation an wenn keine .md Dateien gefunden werden.

    Args:
        start_dir: Das Startverzeichnis für die Dateiauswahl.

    Returns:
        Der ausgewählte Dateipfad oder None wenn abgebrochen.
    """
    custom_style = Style(
        [
            ("qmark", "fg:cyan bold"),
            ("question", "fg:white bold"),
            ("answer", "fg:green bold"),
            ("pointer", "fg:cyan bold"),
            ("highlighted", "fg:cyan bold"),
            ("selected", "fg:green"),
            ("separator", "fg:gray"),
            ("instruction", "fg:gray"),
            ("text", "fg:white"),
        ]
    )

    files = get_markdown_files(start_dir)

    if not files:
        subdirs = sorted([d for d in start_dir.iterdir() if d.is_dir()])
        if subdirs:
            subdir = questionary.select(
                "Keine .md Dateien gefunden. Wähle einen Unterordner:",
                choices=[str(d.name) for d in subdirs] + ["[..] Übergeordnet"],
                style=custom_style,
            ).ask()

            if subdir is None:
                return None

            if subdir == "[..] Übergeordnet":
                return select_markdown_file(start_dir.parent)
            return select_markdown_file(start_dir / subdir)
        else:
            console.print("[red]Keine .md Dateien gefunden![/red]")
            return None

    file_choices = []
    for f in files:
        size = f.stat().st_size
        if size < 1024:
            size_str = f"{size} B"
        elif size < 1024 * 1024:
            size_str = f"{size / 1024:.1f} KB"
        else:
            size_str = f"{size / (1024 * 1024):.1f} MB"

        file_choices.append(
            {"name": f.name, "display": f"{f.name} ({size_str})", "path": f}
        )

    choices = [fc["display"] for fc in file_choices] + ["[Ordner wechseln]"]

    selected = questionary.select(
        "Wähle eine .md Datei:",
        choices=choices,
        style=custom_style,
    ).ask()

    if selected is None or selected == "[Ordner wechseln]":
        subdirs = sorted([d for d in start_dir.iterdir() if d.is_dir()])
        if subdirs:
            subdir = questionary.select(
                "Wähle einen Ordner:",
                choices=[str(d.name) for d in subdirs] + ["[..] Übergeordnet"],
                style=custom_style,
            ).ask()

            if subdir is None:
                return None

            if subdir == "[..] Übergeordnet":
                return select_markdown_file(start_dir.parent)
            return select_markdown_file(start_dir / subdir)
        if start_dir.parent != start_dir:
            return select_markdown_file(start_dir.parent)
        return None

    for fc in file_choices:
        if fc["display"] == selected:
            return fc["path"]

    return None


def convert_html_tables_in_file(md_path: Path) -> None:
    """Wandle alle HTML-Tabellen in einer .md Datei in Markdown-Tabellen um.

    Liest die Datei, sendet den Inhalt an das Tabellenkonvertierungs-Modell
    in koboldcpp und speichert das Ergebnis zurück in dieselbe Datei.

    Args:
        md_path: Pfad zur Markdown-Datei.
    """
    content = md_path.read_text(encoding="utf-8")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task(
            "[cyan]Konvertiere HTML-Tabellen zu Markdown...[/cyan]"
        )

        try:
            model_name = resolve_model_id(TABLE_CONVERSION_MODEL)
            messages = [{"role": "user", "content": HTML_TO_MD_TABLE_PROMPT + "\n\n" + content}]

            progress.update(
                task,
                description=f"[yellow]Verarbeite {md_path.name} mit {model_name}...[/yellow]",
            )

            converted = chat_completion(model_name, messages)

            # Überflüssige Code-Block-Auszeichnungen entfernen
            # falls das Modell trotzdem ```markdown verwendet
            converted = converted.strip()
            if converted.startswith("```markdown"):
                converted = converted[len("```markdown") :].strip()
            if converted.startswith("```"):
                converted = converted[3:].strip()
            if converted.endswith("```"):
                converted = converted[:-3].strip()

            md_path.write_text(converted, encoding="utf-8")

            progress.update(
                task,
                description=f"[green]Fertig: {md_path.name} aktualisiert[/green]",
            )
            console.print(
                f"\n[bold green]Fertig![/bold green] {md_path.name} wurde aktualisiert."
            )

        except Exception as e:
            progress.update(
                task,
                description=f"[red]Fehler bei Konvertierung: {e}[/red]",
            )
            console.print(f"\n[bold red]Fehler:[/bold red] {e}\n")
            raise


def main():
    """Hauptfunktion: Dateiauswahl, OCR-Verarbeitung, Speichern."""
    console.print("\n[bold cyan]OCR to Markdown Tool v1.22.0[/bold cyan]\n")

    table_mode = "-t" in sys.argv
    debug_mode = "-d" in sys.argv

    # -t Flag: HTML-zu-Markdown Tabellenkonvertierung
    if table_mode:
        md_file = select_markdown_file(Path.cwd())
        if md_file is None:
            console.print("[yellow]Abgebrochen.[/yellow]")
            return
        console.print(f"\n[green]Gewählt:[/green] {md_file.name}\n")
        convert_html_tables_in_file(md_file)
        return

    # Startverzeichnis bestimmen (Standard: aktuelles Arbeitsverzeichnis)
    start_dir = Path.cwd()
    for arg in sys.argv[1:]:
        if arg == "-d":
            continue
        arg_path = Path(arg)
        if arg_path.is_dir():
            start_dir = arg_path
        elif arg_path.is_file():
            start_dir = arg_path.parent

    # Datei über TUI auswählen
    selected_file = select_file(start_dir)

    if selected_file is None:
        console.print("[yellow]Abgebrochen.[/yellow]")
        return

    console.print(f"\n[green]Gewählt:[/green] {selected_file.name}\n")

    try:
        ext = selected_file.suffix.lower()

        # PDF oder Bild verarbeiten
        if ext == ".pdf":
            language, content = process_pdf(selected_file)
        else:
            language, content = process_image_file(selected_file)

        # OCR-Text nur mit -d Flag nachbearbeiten
        if debug_mode:
            content = refine_markdown(content)

        # Ergebnis als Markdown-Datei speichern
        output_path = save_markdown(selected_file, language, content)

        # Fertige Markdown-Datei mit rumdl formatieren (falls installiert)
        rumdl_used = run_rumdl(output_path)

        # Bei PDF-Input: OCR-Text auch in die Quell-PDF einfügen
        if ext == ".pdf":
            console.print("[cyan]Füge OCR-Text in Quell-PDF ein...[/cyan]")
            pdf_text = (
                strip_frontmatter(output_path.read_text(encoding="utf-8"))
                if rumdl_used
                else content
            )
            insert_text_into_pdf(selected_file, pdf_text)
            console.print(
                "[green]OCR-Text als durchsuchbare Ebene in Quell-PDF eingefügt (Modus 3).[/green]"
            )

        console.print("\n[bold green]Fertig![/bold green]")
        console.print(f"[green]Sprache:[/green] {language}")
        console.print(f"[green]Markdown gespeichert:[/green] {output_path}")
        if ext == ".pdf":
            console.print(f"[green]PDF aktualisiert:[/green] {selected_file}")
        console.print()

    except Exception as e:
        console.print(f"\n[bold red]Fehler:[/bold red] {e}\n")
        raise


if __name__ == "__main__":
    main()
