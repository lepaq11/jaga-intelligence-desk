# Jaga Intelligence Desk

Zaplecze techniczne dla redakcyjnego systemu **JagaUpdates**.

Docelowo system będzie monitorował kanały YouTube o polskiej piłce i Jagiellonii
Białystok, pobierał nowe materiały, wyciągał transkrypcje, segmentował je
tematycznie, wykrywał fragmenty o Jagiellonii, budował bazę cytatów/tez/opinii
dziennikarzy oraz generował pomysły na tweety, artykuły i komendy `yt-dlp` do
pobierania krótkich klipów.

Obecnie zaimplementowane są pierwsze etapy MVP:

- YouTube Discovery,
- Download Subtitles (VTT),
- Parse VTT do tabeli `transcript_cues`,
- Segmentacja transkrypcji do `transcript_segments`,
- Ekstrakcja claims do `transcript_claims` (tryby `--mock`, `--dry-run`, `--provider gemini`).

## Co robi etap 1 (YouTube Discovery)

- Czyta konfigurację kanałów i ich źródeł z `config/channels.yaml`.
- Dla każdego **aktywnego** kanału pobiera najnowsze materiały z jednego lub wielu
  źródeł (`/videos`, `/streams`) przez `yt-dlp` w trybie metadanych (bez pobierania wideo).
- Zapisuje nowe filmy do SQLite (`data/jaga.sqlite`).
- Pomija filmy, które już są w bazie (po `video_id`).
- Wypisuje czytelny JSON na stdout, gotowy do użycia w n8n (Execute Command).

## Struktura projektu

```text
jaga-intelligence-desk/
  requirements.txt
  requirements-dev.txt   # pytest, ruff (CI / lokalne testy)
  pyproject.toml         # pytest + ruff
  README.md
  schema.sql
  panel_web.py           # lekki panel FastAPI (Mikrus)
  .github/workflows/ci.yml
  config/
    channels.yaml        # konfiguracja kanałów YouTube
    watch_terms.yaml     # słowa kluczowe do przyszłej analizy transkrypcji
    digest.yaml          # godziny skanu/skrótu, min. materiałów
    clips.yaml           # klip pionowy 9:16 (rozdzielczość, font, CRF…)
    prompts/             # szablony promptów Gemini
  deploy/
    jaga-scan.service/.timer    # 20:00 + 22:00 Europe/Warsaw
    jaga-digest.service/.timer  # 23:00 Europe/Warsaw (Persistent)
  data/
    jaga.sqlite          # baza SQLite (tworzona przez init_db.py)
  transcripts/
    raw/                 # pobrane pliki VTT (napisy/transkrypcje)
  logs/                  # logi skryptów
  apps/
    jaga_desk.py         # lokalny panel NiceGUI do review claims
  tests/                 # pytest (nigdy nie używa data/jaga.sqlite)
    conftest.py
    test_*.py
  scripts/
    common.py            # wspólne helpery: ścieżki, logowanie, config, DB
    init_db.py           # inicjalizacja bazy i wczytanie kanałów
    discover_youtube.py  # discovery najnowszych filmów
    download_subtitles.py # pobieranie napisów/transkrypcji VTT
    parse_vtt.py          # parsowanie VTT do tabeli transcript_cues
    segment_transcript.py # segmentacja cue + watch_terms scoring
    clean_segments.py     # Gemini: oczyszczanie tekstu + skrót „Najważniejsze”
    build_digest.py       # dzienny skrót „Co mówiono o Jadze”
    pipeline.py           # wspólne kroki pipeline + workflow_jobs + flock
    scan_and_process_new.py  # skan + przetwórz (systemd timer)
    caption_align.py      # czasy napisów do klipu 9:16
    vertical_clip.py      # filtr ffmpeg 9:16 + ASS
    extract_claims.py     # ekstrakcja claims (mock + Gemini provider)
    show_claims.py        # podgląd claims w terminalu
    export_claims.py      # eksport claims do CSV / Markdown
    backup_db.py          # kopia zapasowa data/jaga.sqlite → backups/
    start_panel.sh        # uruchom panel NiceGUI w tmux (VM)
    stop_panel.sh         # zatrzymaj sesję tmux jaga-panel
    status_panel.sh       # status panelu, portu 8080, .env, cookies
    update_vm.sh          # backup + git pull + deps + restart panelu (VM)
  backups/                # kopie bazy (ignorowane w git)
```

## Bezpieczeństwo bazy SQLite

Produkcyjna baza to `data/jaga.sqlite`. **Przed większymi operacjami** (masowa
segmentacja, ekstrakcja Gemini, re-segmentacja wielu filmów) zrób kopię:

```bash
python scripts/backup_db.py
python scripts/backup_db.py --keep-last 20
```

Skrypt tworzy `backups/jaga-YYYYMMDD-HHMMSS.sqlite` (folder `backups/` nie trafia
do repozytorium). Domyślnie **nie usuwa** starszych kopii. Opcja `--keep-last N`
zostawia tylko N najnowszych plików w `backups/` (używana też przez
`scripts/update_vm.sh` z `--keep-last 30`). Nie backupuje `.env`, cookies, VTT ani logów.

**Testy** żyją w `tests/` (pytest). Fixture `tmp_db` w `tests/conftest.py` tworzy
tymczasową bazę ze `schema.sql`, ustawia `JAGA_DB_PATH` i **wywala test**, jeśli
mtime `data/jaga.sqlite` się zmieni (albo jeśli test utworzy produkcyjną bazę).
Subprocesy testowe dostają `JAGA_DB_PATH` z pełnym `os.environ`.

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q                  # domyślnie bez markerów integration
pytest -m integration      # testy wymagające ffmpeg / yt-dlp / sieci / GEMINI_API_KEY
python tests/test_claim_grounding.py   # nadal działa jako skrypt
```

W panelie NiceGUI jest też przycisk **Backup database**.

W `.gitignore` ignorowane są m.in.: `data/`, `logs/`, `transcripts/raw/`, `exports/`,
`secrets/` (cookies YouTube),
`clips/`, `backups/`, `.env`, `.venv/`, `.DS_Store`.

## Wymagania

- Python 3.14 (Mikrus)
- `yt-dlp`, `pyyaml`, `google-genai` i `nicegui` (instalowane z `requirements.txt`)
- `tmux` (panel na Mikrusie), opcjonalnie Deno w `~/.deno` (solver JS dla yt-dlp)

## VM operations

Projekt na Google Cloud VM (Ubuntu 24.04) w katalogu `~/jaga-intelligence-desk`.
Panel NiceGUI działa w sesji tmux `jaga-panel` na `127.0.0.1:8080`.

### Start panelu

```bash
./scripts/start_panel.sh
```

Uruchamia `python apps/jaga_desk.py` w tmux, logi: `logs/panel.log`.
Jeśli sesja już działa, skrypt nie startuje drugiej instancji.

### Stop panelu

```bash
./scripts/stop_panel.sh
```

### Status panelu

```bash
./scripts/status_panel.sh
```

Pokazuje stan tmux, port 8080, obecność `.env` / `GEMINI_API_KEY` / cookies
(bez wartości kluczy) oraz ostatnie 30 linii `logs/panel.log`.

### Aktualizacja VM po pushu z Maca

```bash
./scripts/update_vm.sh
```

Workflow: sprawdzenie czystego `git status` → backup bazy (`--keep-last 30`) →
`git pull` → `pip install` → `init_db.py` → `py_compile` → restart panelu.

### Tunel z Maca

```bash
gcloud compute ssh bartek_lepak1234@n8n-bartek-serwer --zone us-central1-f -- -N -L 8081:127.0.0.1:8080
```

Potem w przeglądarce:

```text
http://127.0.0.1:8081
```

## Instalacja

### 1. Utwórz virtualenv

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Zainstaluj zależności

```bash
pip install -r requirements.txt
```

### 3. Zainicjalizuj bazę

Tworzy folder `data/`, bazę `data/jaga.sqlite`, wykonuje `schema.sql`
i wczytuje kanały z `config/channels.yaml`. Można uruchamiać wielokrotnie –
kanały nie są duplikowane.

```bash
python scripts/init_db.py
```

### 4. Uruchom discovery

```bash
python scripts/discover_youtube.py
```

Przykładowy output (stdout):

```json
{
  "new_videos_count": 2,
  "skipped_existing_count": 5,
  "channels_checked": 2,
  "sources_checked": 4,
  "new_videos": [
    {
      "video_id": "abc123",
      "title": "Tytuł filmu",
      "url": "https://www.youtube.com/watch?v=abc123",
      "channel_id": "kanal_sportowy",
      "channel_name": "Kanał Sportowy",
      "source_kind": "streams",
      "source_url": "https://www.youtube.com/@Kanal_Sportowy/streams",
      "upload_date": null,
      "duration": 7200
    }
  ]
}
```

Logi trafiają na stderr oraz do `logs/discover_youtube.log`, więc stdout
zawiera wyłącznie czysty JSON.

### 5. Pobierz napisy / transkrypcje (VTT)

Drugi krok pipeline'u. Bierze z bazy filmy z `transcript_status` wśród:
`not_started`, `error`, `download_error`, `no_transcript` (retry po błędzie),
uruchamia `yt-dlp` w trybie pobierania **samych napisów** (bez wideo) i zapisuje
pliki VTT do `transcripts/raw/`. Następnie aktualizuje bazę:

- `transcript_status = 'downloaded'` + `transcript_path` — gdy znaleziono plik VTT,
- `transcript_status = 'no_transcript'` — gdy film nie ma napisów,
- `transcript_status = 'download_deferred'` — zaplanowany live / premiere (napisy jeszcze niedostępne),
- `transcript_status = 'download_error'` — gdy yt-dlp nie zapisał VTT (VM / bot-check),
- `transcript_status = 'error'` — nieoczekiwany błąd skryptu.

Na VM / Google Cloud YouTube często wymaga cookies i solvera JS (EJS). Skrypt
automatycznie dodaje `--remote-components ejs:github` i `--ignore-no-formats-error`
oraz używa `secrets/youtube-cookies.txt`, jeśli plik istnieje — patrz sekcja
[YouTube downloads on VM / cookies](#youtube-downloads-on-vm--cookies).

```bash
python scripts/download_subtitles.py --limit 3
python scripts/download_subtitles.py --video-id VIDEO_ID
python scripts/download_subtitles.py --video-id at8BbLJQ-PQ
```

- `--limit N` — ile filmów przetworzyć w jednym uruchomieniu (domyślnie 5).
- `--video-id ID` — tylko ten film (ignoruje `--limit`); przy statusie spoza listy
  eligible zwraca JSON z `checked_videos_count: 0` i `skip_reason` (bez crasha).
- `--force` — jawny retry: pobierz ponownie nawet gdy VTT już istnieje lub status to
  `downloaded` / `parsed` / `segmented` (przycisk **Download subtitles** w GUI
  przekazuje `--force`).

**Języki napisów:** yt-dlp używa `--sub-langs pl-orig,pl.*,pl,en-orig,en.*,en`.
Dla polskich kanałów preferujemy **`pl-orig`** (Polish Original) jako `transcript_path`,
bo zwykłe **`pl`** bywa innym wariantem napisów (np. auto-tłumaczenie lub skrócona
wersja) i może nie zawierać fragmentów widocznych w odtwarzaczu YouTube.

Priorytet wyboru pliku VTT na dysku:

1. `<id>.pl-orig.vtt`
2. inne polskie `<id>.pl-*.vtt`
3. `<id>.pl.vtt`
4. `<id>.en-orig.vtt` → inne `en-*` → `<id>.en.vtt` → dowolny `.vtt`

Bez `--force` skrypt **nie** nadpisuje istniejącego VTT, gdy film ma status
`downloaded` / `parsed` / `segmented`. Retry (statusy eligible albo **Resume download**)
oraz `--force` uruchamiają yt-dlp ponownie.

Przykładowy output (stdout):

```json
{
  "checked_videos_count": 3,
  "downloaded_count": 2,
  "no_transcript_count": 1,
  "error_count": 0,
  "cookies_used": true,
  "remote_components_enabled": true,
  "ignore_no_formats_error": true,
  "results": [
    {
      "video_id": "abc123",
      "title": "Tytuł filmu",
      "url": "https://www.youtube.com/watch?v=abc123",
      "channel_name": "Meczyki",
      "transcript_status": "downloaded",
      "transcript_path": "transcripts/raw/abc123.pl-orig.vtt",
      "selected_sub_lang": "pl-orig",
      "downloaded_files": [
        "transcripts/raw/abc123.pl-orig.vtt",
        "transcripts/raw/abc123.pl.vtt"
      ],
      "cookies_used": true,
      "remote_components_enabled": true,
      "ignore_no_formats_error": true,
      "skipped_existing": false
    }
  ]
}
```

Logi trafiają na stderr oraz do `logs/download_subtitles.log`.

### YouTube downloads on VM / cookies

Na VM (np. Google Cloud) YouTube często zwraca bot-check (`Sign in to confirm
you're not a bot`) albo wymaga solvera challenge (`n challenge solving failed`).

**Opcjonalne cookies:** wyeksportuj sesję z przeglądarki do pliku Netscape cookies i
zapisz jako `secrets/youtube-cookies.txt`. Katalog `secrets/` jest w `.gitignore` —
**nie commituj** tego pliku.

Skrypt `download_subtitles.py`:

- automatycznie dodaje `--cookies secrets/youtube-cookies.txt`, gdy plik istnieje i
  jest niepusty / czytelny (bez logowania zawartości),
- zawsze używa `--remote-components ejs:github` (solver JS; na VM zwykle potrzebny
  Deno + ten komponent),
- zawsze używa `--ignore-no-formats-error` (pobieramy tylko napisy, nie wideo).

Ręczny test na VM:

```bash
python scripts/download_subtitles.py --video-id k4xjYOFUo8c --force
ls -lh transcripts/raw | grep k4xjYOFUo8c
```

Przy sukcesie JSON powinien zawierać m.in. `downloaded_count: 1`, `cookies_used: true`,
`remote_components_enabled: true`, `transcript_path` wskazujący na `.vtt`.

**Zaplanowane live / premiere:** yt-dlp może zwrócić komunikat typu
`This live event will begin in …`. To nie jest błąd pobierania — skrypt ustawia
`transcript_status = 'download_deferred'` i `skip_reason = 'live_event_not_started'`
(bez zwiększania `error_count`). Po starcie transmisji użyj **Retry later / Resume download**
w GUI albo `--force`.

Sprawdzenie stanu bazy:

```bash
sqlite3 data/jaga.sqlite "SELECT video_id, title, transcript_status, transcript_path FROM videos;"
```

### 6. Parsuj pliki VTT do cue

Trzeci krok pipeline'u. Skrypt pobiera z bazy filmy z
`transcript_status` wśród `downloaded`, `parse_error` (retry), czyta plik z
`transcript_path`, parsuje cue z timestampami i zapisuje je do tabeli `transcript_cues`.

Następnie:

- usuwa stare cue dla filmu (`DELETE FROM transcript_cues WHERE video_id = ?`),
- ustawia `transcript_status = 'parsed'` przy poprawnym parsowaniu,
- ustawia `transcript_status = 'parse_error'` gdy plik nie istnieje albo nie ma cue.

```bash
python scripts/parse_vtt.py --limit 3
python scripts/parse_vtt.py --video-id VIDEO_ID
python scripts/parse_vtt.py --video-id at8BbLJQ-PQ
```

- `--limit N` — ile filmów sparsować w jednym uruchomieniu (domyślnie 5).
- `--video-id ID` — tylko ten film (ignoruje `--limit`); przy statusie spoza listy
  eligible zwraca JSON z `checked_videos_count: 0` i `skip_reason`.
- stdout zawiera tylko JSON; logi idą na stderr i do `logs/parse_vtt.log`.

Przykładowy output (stdout):

```json
{
  "checked_videos_count": 3,
  "parsed_count": 3,
  "parse_error_count": 0,
  "results": [
    {
      "video_id": "abc123",
      "title": "Tytuł filmu",
      "transcript_path": "transcripts/raw/abc123.pl.vtt",
      "transcript_status": "parsed",
      "cue_count": 421
    }
  ]
}
```

Sprawdzenie cue w bazie:

```bash
sqlite3 data/jaga.sqlite "SELECT video_id, start_time, end_time, text FROM transcript_cues LIMIT 10;"
```

### 7. Segmentuj transkrypcję

Czwarty krok pipeline'u. Skrypt pobiera filmy z `transcript_status = 'parsed'`,
łączy cue w segmenty ok. 60–120 sekund, usuwa powtórzenia rolling captions,
opcjonalnie skraca bloki sponsorowe na początku segmentu, ocenia segmenty
wobec `config/watch_terms.yaml` i zapisuje wynik do `transcript_segments`.

### 7b. Oczyszczanie tekstu segmentów (Gemini)

Po segmentacji panel może wywołać `scripts/clean_segments.py`, które redaguje
transkrypcję (interpunkcja, oczywiste błędy ASR, skrót „Najważniejsze”) **bez
zmiany oryginału** w `transcript_segments`.

- Kwalifikacja: tylko `is_jaga_related=1`, ≥ `min_mentions` (domyślnie **2**)
  niednachodzących wzmianek (`watch_terms` + osoby `current`; longest-match).
- Konfiguracja: [`config/cleanup.yaml`](config/cleanup.yaml) (`enabled`,
  `max_segments_per_stream`, `prompt_version`, `requests_per_minute`, `max_retries`).
  Model: [`config/ai.yaml`](config/ai.yaml) (`gemini_model`). Prompt: `config/prompts/clean_segment.md`.
- Wynik w `segment_cleanups` (`cleaned_text`, `corrections_json`, `key_sentences_json`,
  `status` / `summary_status`, **`reason`**, **`attempts`**). Przy `error`/`failed_validation`
  panel pokazuje znacznik z tooltipem powodu.
- Limity darmowego planu: odstęp wg `requests_per_minute`, retry 429/503 (do `max_retries`);
  dzienny limit → `daily_quota` i przerwanie streamu; 404 modelu → czytelny komunikat.
- **Koszt:** liczba wywołań Gemini ≈ liczba kwalifikujących się segmentów
  (cap: `max_segments_per_stream`). Brak `GEMINI_API_KEY` → krok `skipped`, stream
  nie jest błędem.
- CLI: `python scripts/clean_segments.py --video-id=ID [--limit N] [--dry-run] [--force]`
- Panel: akcja **Oczyść tekst AI** (menu ⋯ / zbiorczo) oraz domyślny podgląd
  oczyszczonego tekstu / skrótu w kartach segmentów.

### 7c. Dzienny skrót „Co mówiono o Jadze”

Automatyczny skrót z `key_sentences` (lub nieoczyszczonych fragmentów wokół trafień)
dla streamów z dnia (Europe/Warsaw) mających ≥ 1 segment `is_jaga_related=1`.
Budowany tylko gdy materiałów jest ≥ `min_materials` z [`config/digest.yaml`](config/digest.yaml);
inaczej status `insufficient` (np. `2/3`) **bez** wywołania AI.

- Konfiguracja godzin i progu: `config/digest.yaml` (`run_time`, `scan_times`, `min_materials`).
  **Nie hardcoduj** tych godzin w kodzie / UI — panel czyta je z configu.
- Grupowanie tematów: jedno wywołanie Gemini (model z `config/ai.yaml`), prompt
  `config/prompts/digest_topics.md`. Model zwraca tylko tytuły + `sentence_ids`;
  walidacja w kodzie (obce id / duplikaty → odrzucenie, sieroty → temat „Inne”).
  Błąd / brak klucza → `ok_fallback` (grupowanie po streamie).
- Późne streamy z wczoraj (przetworzone po wczorajszym skrócie) → sekcja
  `Dopisane po {run_time} (wczoraj)` w dzisiejszym skrócie; **nie** liczą się do progu.
- CLI: `python scripts/build_digest.py [--date YYYY-MM-DD] [--force] [--dry-run]`
- Panel (zakładka **Skrót**): nawigacja dni, kopiowanie, „Wygeneruj teraz” (kolejka workflow).

#### Systemd (Mikrus / VM) — skan wieczorem + skrót

Godziny w unitach muszą odpowiadać `config/digest.yaml` (domyślnie skan `20:00` i `22:00`,
skrót `23:00`, strefa `Europe/Warsaw`). `GEMINI_API_KEY` z `.env` przez `EnvironmentFile`.

```bash
sudo cp deploy/jaga-scan.service deploy/jaga-scan.timer /etc/systemd/system/
sudo cp deploy/jaga-digest.service deploy/jaga-digest.timer /etc/systemd/system/
# Dopasuj WorkingDirectory / EnvironmentFile / ExecStart do ścieżki instalacji
sudo systemctl daemon-reload
sudo systemctl enable --now jaga-scan.timer jaga-digest.timer
systemctl list-timers 'jaga-*'
```

- `jaga-scan.timer` — dwie linie `OnCalendar` (skan + przetworzenie nowych streamów
  przez `scripts/scan_and_process_new.py`; flock blokuje równoległy drugi skan).
  Kroki download→parse→segment→cleanup i zapis `workflow_jobs` pochodzą z
  `scripts/pipeline.py` (to samo źródło co panel). Blokada per `video_id` w
  `data/locks/` zapobiega równoległemu przetwarzaniu z panelem; zajęty stream
  jest pomijany w timerze / zwraca 409 w panelu i widać go jako „Przetwarzanie…”.
  Ponawianie `download_error`/`error`: `max_stream_retries` w `config/digest.yaml`
  (licznik `videos.process_attempts`).
- `jaga-digest.timer` — `OnCalendar=*-*-* 23:00:00 Europe/Warsaw`, `Persistent=true`
  (po starcie serwera dogoni pominięty przebieg).

### 7d. Klip pionowy 9:16 z napisami (panel Mikrus)

Obok „Wytnij i pobierz MP4” jest **Pionowy z napisami**: ta sama kolejka ciężkich zadań
(yt-dlp `--download-sections` + ffmpeg), wyjście **720×1280** z rozmytym tłem.
Plakietka (kanał · data), tytuł i stopka oraz timed napisy są w **jednym pliku ASS**
(libass; bez `drawtext` — unikamy problemów z `: " %` i łamaniem linii).

- Konfiguracja: [`config/clips.yaml`](config/clips.yaml) (rozdzielczość, CRF, preset, font,
  limity napisów, `max_vertical_seconds: 90`).
- Czasy napisów: `scripts/caption_align.py` — słowa z `transcript_cues` + dopasowanie
  `cleaned_text` (`fold_polish` + `SequenceMatcher`); poniżej progu → fallback z cues
  (`dedupe_rolling_captions`). Terminy o Jadze na żółto (jak podświetlenie w panelu).
- **Font z polskimi znakami** (DejaVu):  
  `sudo apt-get install -y fonts-dejavu-core`  
  Ścieżki w `config/clips.yaml` (`font_file` / `font_file_bold`).
- Przed renderem: podgląd tytułu i linii napisów (edycja tekstu, bez zmiany czasów).
  Gotowy plik w kolejce klipów z oznaczeniem **9:16**.

**Disambiguation nazwisk:** pojedyncze nazwiska w `watch_terms.yaml` (np. *Szymański*,
*Kucharski*, nazwiska zawodników) mogą dawać false positives — inny piłkarz / reprezentacja
vs osoba z Jagiellonii. Moduł `scripts/term_disambiguation.py` (osoby z `config/people.yaml`)
stosuje reguły:

- samo nazwisko ambiguous → słaby sygnał (+1), **nie** oznacza segmentu jako Jaga-related bez kontekstu;
- pełne imię+nazwisko (np. *Radosław Kucharski*, *Maciej Szymański*) → mocny sygnał;
- nazwisko + kontekst Jagiellonii (Białystok, pion sportowy, dyrektor sportowy, …) → mocny sygnał;
- nazwisko + negatywny kontekst (Legia, reprezentacja, kadra, Cezary Kucharski, …) bez Jagi → pomijane;
- osoby ze `status: former` (np. *Łukasz Masłowski*) **nie** dają sygnału Jagi w segmentacji.

W GUI **Debug transcript search** przy takim trafieniu pojawia ostrzeżenie:
*Ambiguous surname match — requires Jaga context.*

#### Jak zaktualizować osoby po zmianach kadrowych

Edytuj **tylko** [`config/people.yaml`](config/people.yaml):

1. Ustaw `status: former` i nowy `club` / `role` dla odchodzącej osoby.
2. Dodaj nową osobę z `status: current`, `role`, `aliases` (odmiany, wariant bez polskich znaków) oraz ewentualnie `ambiguous_surname: true` i `negative_context`.
3. Jeśli potrzebujesz nowych fraz w segmentacji (pełne imię w `watch_terms`), dopisz je w [`config/watch_terms.yaml`](config/watch_terms.yaml) — bez hardcodu w Pythonie.
4. Nie trzeba przeliczać starych segmentów/claimów w bazie; nowe reguły obowiązują przy kolejnych przebiegach pipeline’u.

Skrypty czytające osoby: `term_disambiguation.py`, `extract_claims.py`, `generate_tweet_drafts.py`, `create_article_draft.py` (przez `scripts/people_config.py`).

```bash
python scripts/segment_transcript.py --limit 3
python scripts/segment_transcript.py --limit 3 --preview 10
python scripts/segment_transcript.py --video-id u_KhMlaT6Ok --preview 10
```

Opcjonalne parametry długości segmentów:

```bash
python scripts/segment_transcript.py --limit 3 --target-seconds 90 --min-seconds 45 --max-seconds 120 --max-chars 1800 --min-chars 250 --preview 10
```

- `--limit N` — ile filmów przetworzyć (domyślnie 5).
- `--video-id ID` — segmentuj wyłącznie wskazany film (ignoruje `--limit`).
- `--min-chars N` — minimalna długość segmentu do zapisania (domyślnie 250; segmenty z watch terms mogą być krótsze).
- `--preview N` — wypisuje N przykładowych oczyszczonych segmentów na stderr (stdout pozostaje czystym JSON-em).
- stdout zawiera tylko JSON; logi idą na stderr i do `logs/segment_transcript.log`.

#### Tryb szybki: `--only-matching-cues`

Pełna segmentacja przetwarza wszystkie cue w filmie, co na długich streamach
(kilkanaście tysięcy cue) może trwać kilka minut. Tryb szybki ogranicza
przetwarzanie do fragmentów wokół dopasowań watch terms:

```bash
python scripts/segment_transcript.py --video-id ID --only-matching-cues
python scripts/segment_transcript.py --video-id ID --only-matching-cues --match-window-seconds 120 --preview 5
python scripts/segment_transcript.py --video-id at8BbLJQ-PQ --only-matching-cues --match-window-seconds 60 --fast-cleanup --preview 5
```

`--fast-cleanup` pomija wolne `remove_scattered_short_repeats()` i n-gramy; zostaje
podstawowe czyszczenie i prosta deduplikacja słów. Dodatkowo segmenty dłuższe niż
2500 znaków i tak nie przechodzą ciężkiego cleanupu (bez `--fast-cleanup`).

Działanie:

1. Znajduje cue zawierające któryś term z `config/watch_terms.yaml`.
2. Dla każdego trafienia buduje okno: `start − window_seconds … end + window_seconds`.
3. Scala nachodzące okna.
4. Segmentuje wyłącznie cue wewnątrz tych okien.
5. Zapisuje do `transcript_segments` tak jak tryb normalny (scoring, `is_jaga_related`).

| Tryb | Kiedy używać |
|------|-------------|
| normalny (bez flagi) | dokładna segmentacja całego wideo, pipeline produkcyjny |
| `--only-matching-cues` | szybkie lokalne sprawdzenie na starym MacBooku, duże streamy |

`--match-window-seconds` — ile sekund po obu stronach trafienia dodać do okna
(domyślnie 120).

Przykładowy output (stdout):

```json
{
  "checked_videos_count": 3,
  "segmented_count": 3,
  "segment_error_count": 0,
  "segments_created_count": 27,
  "jaga_related_segments_count": 4,
  "results": [
    {
      "video_id": "abc123",
      "title": "Tytuł filmu",
      "transcript_status": "segmented",
      "segments_created": 9,
      "jaga_related_segments": 2
    }
  ]
}
```

Sprawdzenie segmentów w bazie:

```bash
sqlite3 data/jaga.sqlite "SELECT video_id, transcript_status FROM videos;"
sqlite3 data/jaga.sqlite "SELECT video_id, start_time, end_time, is_jaga_related, relevance_score, text FROM transcript_segments LIMIT 10;"
sqlite3 data/jaga.sqlite "SELECT COUNT(*) FROM transcript_segments;"
sqlite3 data/jaga.sqlite "SELECT COUNT(*) FROM transcript_segments WHERE is_jaga_related = 1;"
```

### 8. Ekstrakcja claims (etap 5)

Piąty krok pipeline'u. Skrypt wybiera segmenty `is_jaga_related = 1` w statusie
`pending` / `claim_error`, buduje prompt z `relevant_excerpt`, parsuje odpowiedź JSON
modelu i zapisuje claims do `transcript_claims`.

**Próg `relevance_score`:**

- **Batch** (bez `--video-id`): `--min-score N` (domyślnie **5**) — tylko segmenty
  z `relevance_score >= N`.
- **Per-video** (`--video-id`, w tym **Extract Gemini** z GUI): **wszystkie** pending
  segmenty Jaga-related, **niezależnie od score** — użytkownik świadomie wybrał film.
- Gdy w batch wszystkie segmenty Jaga są poniżej progu, JSON zawiera ostrzeżenie:
  `Jaga segments found, but below extraction min_score.`

Pole **`quote`** w claimie to oczyszczony fragment wypowiedzi z transkrypcji (nie krótki
cytat tweetowy) — szablon promptu w `config/prompts/extract_claims.md`; w bazie obcinany
do 1200 znaków jako limit bezpieczeństwa.

#### Grounding / antyhalucynacje

Claimy muszą być **bezpośrednio wspierane** przez cytat (`quote`) i pełny segment.
Model nie może dopinać Jagiellonii do osoby lub funkcji bez dowodu w tekście
(np. „prezes tymczasowy” bez klubu w cytacie → claim nie może brzmieć „prezes Jagiellonii”).

Po odpowiedzi Gemini skrypt uruchamia `validate_claim_grounding()`:

- `ungrounded_jagiellonia_context` — claim wspomina Jagiellonię, cytat/segment nie,
- `person_role_not_supported_by_quote` — rola osoby spoza klubu przypisana do Jagi bez cytatu,
- `ambiguous_club_context` — zarezerwowane na wieloznaczny kontekst klubów.

Claim z `validation_warning` trafia do bazy ze statusem **`needs_verification`**
(action `ignore`, confidence `low`). W panelu Claims widać badge
**„Wymaga weryfikacji: kontekst niepewny”**.

Test walidacji:

```bash
pytest tests/test_claim_grounding.py -q
# albo: python tests/test_claim_grounding.py
```

Szablon promptu: `config/prompts/extract_claims.md` (sekcja GROUNDING).

**Zalecana kolejność testów:**

```bash
python scripts/extract_claims.py --limit 5 --dry-run --preview-prompts 2
python scripts/extract_claims.py --limit 3 --provider gemini
sqlite3 data/jaga.sqlite "SELECT topic, claim, importance_score, action, tweet_draft FROM transcript_claims LIMIT 10;"
```

Tryby:

```bash
python scripts/extract_claims.py --limit 5 --dry-run
python scripts/extract_claims.py --limit 5 --mock
python scripts/extract_claims.py --limit 3 --provider gemini
python scripts/extract_claims.py --limit 3 --provider gemini --model gemini-2.5-flash
python scripts/extract_claims.py --video-id at8BbLJQ-PQ --limit 10 --provider gemini
```

Parametry:

- `--limit N` — ile segmentów przetworzyć (domyślnie 5; dla Gemini zalecane `--limit 3` lub `--limit 1` na start).
- `--video-id ID` — tylko ten film; **ignoruje `--min-score`** (wszystkie pending Jaga-related). Używane przez GUI **Extract Gemini**.
- `--min-score N` — próg `relevance_score` w trybie batch (domyślnie 5); przy `--video-id` nie stosowany.
- `--dry-run` — wybiera segmenty i buduje prompty, **nic nie zapisuje** do bazy.
- `--mock` — alias `--provider mock`; testowy zapis claims bez API.
- `--provider mock|gemini` — mock lub realny Gemini.
- `--model` — model Gemini (domyślnie `gemini-2.5-flash`).
- `--temperature` — temperatura Gemini (domyślnie `0.2`).
- `--preview-prompts N` — wypisuje N promptów na stderr (stdout = czysty JSON).

#### Gemini provider

Klucz API czytany ze zmiennej środowiskowej `GEMINI_API_KEY`. **Nie commituj** klucza
(plik `.env` jest w `.gitignore`).

**Panel NiceGUI** (`python apps/jaga_desk.py`) ładuje `.env` z katalogu projektu przy
starcie (`python-dotenv`). Subprocessy workflow dziedziczą `os.environ`, więc
**Extract Gemini** z GUI widzi ten sam klucz co terminal po `export`.

Utwórz plik `.env` w katalogu głównym repozytorium:

```bash
# .env — nie commituj (jest w .gitignore)
GEMINI_API_KEY=your_api_key_here
```

Alternatywnie w shellu przed uruchomieniem panelu:

```bash
export GEMINI_API_KEY="..."
python apps/jaga_desk.py
```

W zakładce **Videos** status **Gemini API: configured / missing** pokazuje, czy klucz
jest dostępny. Bez klucza **Extract Gemini** jest zablokowany, a **Run next step** nie
tworzy joba błędu — pokazuje komunikat o braku `GEMINI_API_KEY`.

Ręczne uruchomienie skryptu (poza GUI):

```bash
export GEMINI_API_KEY="..."
python scripts/extract_claims.py --limit 3 --provider gemini
```

Ostrzeżenia:

- Nie commituj `.env` ani kluczy API.
- Najpierw użyj `--dry-run --preview-prompts 2`, potem testuj na `--limit 1` lub `--limit 3`.
- Bez `GEMINI_API_KEY` skrypt kończy się błędem **przed** przetwarzaniem segmentów; baza pozostaje nietknięta.

Statusy segmentu (`transcript_segments.claims_status`): `pending`, `processed`,
`no_claims`, `claim_error`. Komenda `yt-dlp` do klipu (`clip_command`) jest
generowana dla **każdego** zapisanego claimu (niezależnie od `importance_score`
i `action`), o ile segment ma `video_url`, `start_seconds` i `end_seconds`; przy
braku danych pole pozostaje puste.

Przykładowy output Gemini (stdout):

```json
{
  "video_id_filter": "at8BbLJQ-PQ",
  "checked_segments_count": 3,
  "processed_segments_count": 2,
  "no_claims_segments_count": 1,
  "claim_error_count": 0,
  "claims_created_count": 4,
  "provider": "gemini",
  "model": "gemini-2.5-flash",
  "results": [
    {
      "segment_id": 103,
      "video_id": "BYlDLrRrUV0",
      "start_time": "01:27:14.030",
      "end_time": "01:28:45.870",
      "claims_created": 1,
      "claims_status": "processed"
    }
  ]
}
```

Zapytania kontrolne:

```bash
sqlite3 data/jaga.sqlite "SELECT segment_id, claims_status FROM transcript_segments WHERE is_jaga_related = 1 LIMIT 10;"
sqlite3 data/jaga.sqlite "SELECT topic, claim, importance_score, action, tweet_draft FROM transcript_claims LIMIT 10;"
```

## Review/export claims

Przegląd i eksport claims bez ręcznych zapytań SQLite. Skrypty czytają z
`transcript_claims` z JOIN do `videos` (kanał, tytuł, URL).

**`show_claims.py`** — czytelny podgląd w terminalu (stdout to zwykły tekst,
nie JSON):

```bash
python scripts/show_claims.py --limit 20
python scripts/show_claims.py --min-score 5
python scripts/show_claims.py --action tweet
python scripts/show_claims.py --status new --video-id BYlDLrRrUV0
```

Filtry: `--limit` (domyślnie 20), `--min-score` (domyślnie 1),
`--action all|tweet|article|monitor|ignore`, `--status all|new|needs_verification|tweet_candidate|article_candidate|rejected|used_tweet|used_article|archived` (legacy: `reviewed`, `ignored`),
opcjonalnie `--video-id`. Sortowanie: `importance_score DESC`, `claim_id DESC`.

**`export_claims.py`** — eksport do CSV lub Markdown (folder `exports/` tworzony
automatycznie; pliki `.csv` / `.md` są w `.gitignore`):

```bash
python scripts/export_claims.py --format markdown --output exports/claims.md
python scripts/export_claims.py --format csv --output exports/claims.csv
python scripts/export_claims.py --format csv --output exports/claims.csv --min-score 5 --action article
```

Te same filtry co w `show_claims.py` plus `--format csv|markdown` i `--output`.

## NiceGUI local review panel

Lokalny panel redakcyjny (Video Workflow View) uruchamiany jedną komendą:

```bash
pip install -r requirements.txt
python apps/jaga_desk.py
# → http://localhost:8080
```

Panel **nie** obsługuje publikacji na X, pobierania klipów, logowania ani hostingu.
To warstwa redakcyjna nad SQLite — część kroków pipeline można odpalać lokalnie
dla wybranego `video_id`. Przycisk **Backup database** w nagłówku uruchamia
`scripts/backup_db.py`.

### Editorial Claims Queue

Zakładka **Claims** to redakcyjna kolejka pracy — nie surowa lista wyników AI.
Claimy są **kandydatami redakcyjnymi**, nie automatycznie faktami. Odrzucone i użyte
rekordy **nie są kasowane**; znikają tylko z domyślnego Inboxa.

#### Statusy claimów (`transcript_claims.status`)

| Status | Znaczenie |
|--------|-----------|
| `new` | Nowy, jeszcze nieprzejrzany |
| `needs_verification` | Wymaga sprawdzenia (np. słaby cytat, niepewny kontekst) |
| `tweet_candidate` | Nadaje się jako potencjalny tweet |
| `article_candidate` | Materiał / lead do artykułu |
| `rejected` | Śmieć, fałszywy trop, nieistotne |
| `used_tweet` | Użyty w tweecie |
| `used_article` | Użyty w artykule |
| `archived` | Stary wpis poza bieżącą kolejką |

Kompatybilność wsteczna: stare wartości `ignored` traktowane jak `rejected` w filtrach;
`reviewed` / `used` pozostają w bazie i są widoczne przy filtrze **Wszystkie**.

#### Domyślny Inbox

Domyślny filtr **Wszystkie aktywne** pokazuje tylko:

`new`, `needs_verification`, `tweet_candidate`, `article_candidate`

Ukrywa: `rejected`, `used_tweet`, `used_article`, `archived` (oraz legacy `ignored`).

Presety nad listą: **Inbox**, **Do weryfikacji**, **Tweety**, **Artykuły**, **Top score**,
**Ostrzeżenia**, **Użyte**, **Odrzucone**.

#### `validation_warning`

Gdy walidator grounding (`validate_claim_grounding`) wykryje problem, claim dostaje
`validation_warning` (np. `ungrounded_jagiellonia_context`). W GUI: żółty/czerwony badge
**„Wymaga weryfikacji: …”**, wyróżniona karta, sugerowany przycisk **Weryfikuj**.
Świeżo zapisane claimy z ostrzeżeniem mają status `needs_verification`; starsze rekordy
nie są automatycznie nadpisywane.

#### UI karty claimu

- Góra: status, action, score, confidence, `validation_warning`, model, daty.
- Treść: **claim** i **cytat** (cytat ważniejszy wizualnie niż tweet draft).
- Źródło: kanał, tytuł, timestamp, link YouTube.
- Rozwijane: tweet draft, article angle, clip command, szczegóły techniczne.
- Przyciski kopiowania i redakcyjne: Do tweeta, Do artykułu, Weryfikuj, Odrzuć,
  Użyto tweet/artykuł, Archiwizuj, Przywróć nowe.
- Zmiana statusu zapisuje `updated_at`; filtry i zakładka są utrwalane w sesji.

Po aktualizacji schematu uruchom: `python scripts/init_db.py` (kolumna `updated_at`).

### Manual segment from timestamp

Gdy automatyczna segmentacja nie złapie ważnego fragmentu, możesz ręcznie utworzyć
segment z transkrypcji wokół konkretnego czasu w filmie.

**Wymaganie:** muszą istnieć cue w `transcript_cues` (najpierw **Download subtitles** +
**Parse VTT**). Skrypt **nie** zmienia `videos.transcript_status`.

Kolumny segmentu ręcznego: `segment_source='manual_timestamp'`, `manual_timestamp`,
opcjonalnie `manual_note`; `is_jaga_related=1`, `relevance_score=10`,
`matched_terms=["manual_timestamp"]`, `claims_status='pending'`.

#### CLI preview

```bash
python scripts/manual_segment.py \
  --video-id VIDEO_ID \
  --timestamp 01:12:30 \
  --window-before 120 \
  --window-after 120 \
  --preview
```

Timestamp: sekundy (`75`, `75.5`), `MM:SS`, `HH:MM:SS[.ms]`.

#### CLI create

```bash
python scripts/manual_segment.py \
  --video-id VIDEO_ID \
  --timestamp 01:12:30 \
  --window-before 120 \
  --window-after 120 \
  --create
```

Opcjonalnie `--note "Masłowski / dyrektor sportowy"`.

**Duplikaty:** bez `--force` identyczny segment (UNIQUE po `video_id/start/end/text`)
zwraca istniejący `segment_id`. Z `--force` odświeża `claims_status=pending` na
istniejącym rekordzie lub pozwala utworzyć kolejny segment przy nakładającym się
manual timestamp.

#### CLI create + extract

```bash
python scripts/manual_segment.py ... --create --extract --provider gemini
# lub osobno:
python scripts/extract_claims.py --segment-id SEGMENT_ID --provider gemini
```

`extract_claims.py --segment-id` ignoruje `--video-id`, `--limit`, `--min-score`.
Dla ponownej ekstrakcji: `--force` (gdy `claims_status` to `processed` / `no_claims`).

#### GUI

**Videos** → karta filmu → **Zaawansowane akcje** → **Manual segment**:

1. Wpisz timestamp i okno (before/after w sekundach).
2. **Preview** — podgląd tekstu bez zapisu.
3. **Create segment** — zapis do `transcript_segments`.
4. **Create + Extract Gemini** — create, potem `extract_claims.py --segment-id …`.
5. **Show claims for this video** — przejście do Claims z filtrem `video_id`.

Claimy z manual segmentu trafiają do redakcyjnej kolejki Inbox tak jak zwykłe claimy.

### Article Workspace

Zakładka **Articles** to redakcyjne narzędzie do tworzenia **roboczych szkiców artykułów**
z zapisanych claimów (`transcript_claims`). Szkic **nie jest** gotowym opublikowanym
artykułem — to materiał roboczy do dalszej redakcji. Eksport do WordPress / publikacja
to osobny etap.

#### Koszyk claimów

Koszyk trzymany jest w `app.storage.user["article_basket"]` (nie resetuje się przy
zmianie filtrów).

- **Claims** — na każdej karcie: **Add to article basket**; nad listą widać licznik i
  **Create article from basket** (przełącza na Articles i wypełnia Claim IDs).
- **Articles → Article basket** — liczba claimów, lista ID, **Fill Claim IDs from basket**,
  **Clear basket**, **Remove claim**.

#### Wyszukiwanie claimów z całej bazy

**Articles → Find claims for article** — wpisz temat (np. „Masłowski dyrektor sportowy
Jagiellonia”), ustaw zakres dat, statusy, min score, validation i limit. **Search claims**
szuka po polach `topic`, `claim`, `quote`, `article_angle`, `entities`, `people`, `clubs`,
`video_title`, `channel_name` (SQLite LIKE + scoring tokenów).

Przyciski: **Add selected to basket**, **Add top 10 to basket**, **Use selected as Claim IDs**.

Domyślnie ukryte są claimy `rejected`, `archived`, `used_article` (zależnie od filtra
statusów).

#### Generowanie szkicu

**Articles → Create from claims:**

1. Pole `Claim IDs` (np. `12,15,18`), opcjonalnie roboczy tytuł i angle.
2. **Preview draft** — `--dry-run` (bez zapisu; bez Gemini używa mock).
3. **Create draft** — zapis do `article_drafts` + `article_draft_claims`.

**Status generowania:** po kliknięciu Preview/Create przyciski są wyłączone, widać spinner
„Generuję szkic artykułu…”. Ponowny klik podczas generowania jest ignorowany. Po Create
obowiązuje **cooldown 60 s** na ten sam zestaw claimów + tytuł + angle (blokada UI, bez
`sleep()`). Sekcja **Last article generation output** pokazuje komendę, provider, status,
czas i JSON/stderr.

**Ostrzeżenia redakcyjne** (nie blokują generowania): mniej niż 2 claimy, więcej niż 12 claimów,
różne wątki/tematy, claimy z `validation_warning` / `confidence=low` / `needs_verification`.

CLI:

```bash
python scripts/create_article_draft.py --claim-ids 1,2,3 --provider mock --dry-run
python scripts/create_article_draft.py --claim-ids 1,2,3 --provider gemini --save
python scripts/create_article_draft.py --claim-ids 1,2,3 --provider mock --save --force
```

Prompt: `config/prompts/article_draft.md`.

#### Deduplikacja szkiców (`draft_key`)

Kolumna `article_drafts.draft_key` = SHA256 z posortowanych `claim_ids`, tytułu i angle.
Przy `--save` skrypt sprawdza, czy istnieje aktywny szkic (status ≠ `archived`) z tym samym
kluczem — jeśli tak, nie tworzy duplikatu i zwraca JSON z `duplicate: true` i
`existing_article_id`. GUI pokazuje „Taki szkic już istnieje: #123” i **Open existing draft**.
`--force` wymusza utworzenie mimo duplikatu.

W liście szkiców badge **Possible duplicate** i przycisk **Archive similar duplicates**
(dla tego samego `draft_key` lub tytułu + claimów).

#### Lista szkiców

Karty z tytułem, badge statusu, liczbą claimów, datami, lead/summary, angle i ostrzeżeniami.
Filtry: **Aktywne** (domyślnie: draft + needs_review + ready), Draft, Needs review, Ready,
Used, Archived, Wszystkie. Domyślnie ukryte są `used` i `archived`.

#### Statusy szkiców (`article_drafts.status`)

| Status | Znaczenie |
|--------|-----------|
| `draft` | Nowy szkic |
| `needs_review` | Do przeglądu redakcyjnego (np. claimy z ostrzeżeniami) |
| `ready` | Gotowy do użycia |
| `used` | Wykorzystany (powiązane claimy → `used_article`) |
| `archived` | Zarchiwizowany |

#### `validation_warning`

Jeśli wybrane claimy mają `validation_warning`, `confidence=low` lub status
`needs_verification`, GUI pokazuje ostrzeżenie przed generowaniem. Prompt traktuje takie
claimy ostrożnie — nie jako pewnik; szkic może dostać status `needs_review`.

Po `init_db` / aktualizacji schematu:

```bash
python scripts/init_db.py
```

### Zakładka Videos

Centrum operacyjne do pracy **po konkretnym filmie**: pełny łańcuch

**Download subtitles → Parse VTT → Fast segment → Extract Gemini → Show claims**

oraz daty (Dodano film, Ostatni claim), liczniki segmentów / Jaga segmentów / claims,
statusy `videos.status` i `transcript_status`.

Filtry: kanał, `source_kind`, `transcript_status`, **status filmu** (domyślnie **Aktywne**),
tytuł, „tylko z segmentami Jagi”, „tylko z claims”.

Statusy redakcyjne filmu (`videos.status`) — wartości w bazie bez zmian:

| Status | Znaczenie |
|--------|-----------|
| `discovered` | Aktywny materiał do pracy (domyślny po discovery i po **Przywróć**) |
| `ignored` | Nieistotny — **ukryty z domyślnej listy** (przycisk **Ukryj jako nieistotne**) |
| `archived` | Zamknięty / przerobiony / odłożony — **ukryty z domyślnej listy** (**Archiwizuj**) |

**Domyślnie** zakładka Videos pokazuje tylko filmy `status = discovered`. Filmy
`ignored` i `archived` nie zaśmiecają głównej listy po discovery. Presety / filtr
**Status filmu**: **Aktywne**, **Ukryte**, **Archiwum**, **Wszystkie**.

**Przywróć do aktywnych** ustawia `discovered` i przywraca film do workflow.
Dla `ignored` / `archived` workflow (Run next step, Download, Parse, Segment, Gemini)
jest zablokowany; **Show claims** pozostaje dostępne, gdy są claims.

Skrypty discovery/download nadal wybierają filmy po `transcript_status`; ignorowanie
w GUI to osobna warstwa redakcyjna — rekordy **nie są** usuwane z bazy.

Przyciski workflow (subprocess lokalny, spinner + **Last command output**):

| Przycisk | Komenda |
|----------|---------|
| Download subtitles | `download_subtitles.py --video-id …` |
| Parse VTT | `parse_vtt.py --video-id …` |
| Fast segment | `segment_transcript.py --video-id … --only-matching-cues --match-window-seconds 60 --fast-cleanup --preview 5` |
| Manual segment | dialog → `manual_segment.py --video-id … --timestamp … --preview` / `--create` |
| Extract Gemini | `extract_claims.py --video-id … --limit 10 --provider gemini` |
| Ukryj / Archiwizuj / Przywróć | status redakcyjny `videos.status` (w sekcji **Zaawansowane akcje**) |
| Show claims | przełącza na Claims z filtrem `video_id` |

Po zakończeniu subprocess: powiadomienie, **Last command output** na karcie filmu,
odświeżenie listy filmów (i claims, jeśli były zmiany).

#### Video workflow status

Panel **nie** odpala pipeline hurtowo — każdy krok działa **per `video_id`**.

Na karcie filmu:

- **Workflow stepper** — Discovery → Subtitles → Parse → Segment → Claims z badge
  (`done` / `pending` / `running` / `error` / `skipped`),
- **Run next step** — jeden główny przycisk wybiera kolejny krok wg `transcript_status`
  i liczby pending segmentów,
- **Przyciski zaawansowane** (sekcja rozwijana) — ręczne Download / Parse / Segment / Extract,
  Ukryj / Archiwizuj / Przywróć,
- **Running** — spinner + blokada przycisków, gdy w `workflow_jobs` jest job `running`,
- **Last command output** — ostatni job: step, status, czasy, return_code, command, stdout, stderr.

Tabela **`workflow_jobs`** (SQLite, tworzona przez `init_db.py` / start panelu):

| Kolumna | Opis |
|---------|------|
| `video_id`, `step` | Film i krok (`subtitles`, `parsed`, `segmented`, `claims`) |
| `command` | Pełna komenda subprocess |
| `status` | `running` / `success` / `error` / `skipped` |
| `stdout`, `stderr`, `return_code` | Wynik skryptu |

Gdy skrypt zwróci JSON z `checked_videos_count: 0` lub `skip_reason`, GUI pokazuje
**Skipped: …** (nie traktuje tego jak cichy sukces).

Przycisk **Sprawdź nowe transmisje** (zakładka Videos) uruchamia `discover_youtube.py` jako
globalny job (`workflow_jobs`, `video_id=__global__`, `step=discover`). Skrypt czyta aktywne
kanały z `config/channels.yaml`, dodaje **tylko nowe** `video_id` (bez duplikatów, bez
resetu `transcript_status` / `videos.status` istniejących rekordów). Nie pobiera napisów ani
nie uruchamia Gemini — po discovery wybierasz pojedyncze filmy i odpalasz workflow per
`video_id`. Sekcja **Last discovery** pokazuje stdout/stderr ostatniego uruchomienia.

Statusy **deferred** (`download_deferred`, `parse_deferred`, `segment_deferred`, claims
`deferred` na segmentach) mają badge **Wstrzymane** i przycisk **Resume** — dopiero po
resume `Run next step` uruchamia kolejny krok. Na karcie: **Opublikowano** (`upload_date`)
i **Dodano do bazy** (`discovered_at`). Karty mają badge statusu filmu i transkrypcji,
czytelne metadane (ikony) oraz wizualne odróżnienie ukrytych / zarchiwizowanych materiałów.
Domyślne sortowanie: `upload_date DESC`, potem
`discovered_at DESC`. Filtry: workflow state, zakres dat publikacji, presety (Newest online,
Added today, Needs action, …).

### Zakładka Prompts

Edycja szablonu w `config/prompts/extract_claims.md` (używany przez `extract_claims.py`).
Zmiany zapisują się do pliku; skrypt ładuje prompt z tego pliku przy każdym wywołaniu.
## Media assets / Google Drive upload

**Ostrzeżenie:** Wygenerowane klipy są prywatnym archiwum redakcyjnym / roboczym. Nie publikuj ich automatycznie publicznie bez weryfikacji praw autorskich.

Nowy etap pipeline pozwala na automatyczne tworzenie krótkich klipów MP4 z wybranymi claimami oraz eksportowanie ich (wraz z danymi JSON/CSV/MD) na prywatny dysk Google Drive.

### Wymagania systemowe
Do poprawnego działania na VM upewnij się, że masz zainstalowane:
- `yt-dlp` (w środowisku Pythona)
- `ffmpeg` (systemowy pakiet Linux: `sudo apt install ffmpeg`)

### Zmienne środowiskowe (.env)
```env
# Wybierz tryb autoryzacji: 'service_account' (dla Shared Drive) lub 'oauth' (dla prywatnego Gmaila)
GOOGLE_DRIVE_AUTH_MODE=oauth

# Konfiguracja dla trybu 'service_account'
GOOGLE_SERVICE_ACCOUNT_JSON=secrets/google-service-account.json

# Konfiguracja dla trybu 'oauth'
GOOGLE_OAUTH_CLIENT_JSON=secrets/google-oauth-client.json
GOOGLE_DRIVE_TOKEN_JSON=secrets/google-drive-token.json
GOOGLE_OAUTH_REDIRECT_PORT=8090

# ID folderów (wynikowe katalogi)
GOOGLE_DRIVE_CLAIMS_FOLDER_ID=your_claims_folder_id
GOOGLE_DRIVE_CLIPS_FOLDER_ID=your_clips_folder_id
```

### Konfiguracja Google Drive (Service Account / Shared Drives)
1. Utwórz Service Account w Google Cloud Console.
2. Wygeneruj klucz JSON i zapisz go jako `secrets/google-service-account.json`. (Katalog `secrets/` jest ignorowany przez git).
3. Na swoim koncie Google Drive utwórz dwa foldery (np. "Jaga Claims" i "Jaga Clips").
4. **Udostępnij oba foldery** na adres e-mail wygenerowanego Service Accounta z uprawnieniami edytora.
5. Skopiuj ID folderów z URL do zmiennych `.env`.
*Uwaga:* Zwykłe konta "My Drive" mogą zgłosić błąd Storage Quota dla kont typu Service Account. Używaj Service Accountów z dyskami współdzielonymi lub użyj logowania OAuth (niżej).

### Google Drive OAuth upload for personal Gmail
1. Ustaw w `.env`: `GOOGLE_DRIVE_AUTH_MODE=oauth`.
2. Pobierz "OAuth client ID" typu "Desktop app" z Google Cloud Console jako JSON i zapisz go do `secrets/google-oauth-client.json`.
3. Przy pierwszym uruchomieniu uploadu na VM (`python scripts/upload_assets_to_drive.py --pending`), skrypt poprosi o otwarcie linku autoryzacyjnego w przeglądarce i przekieruje token.
4. (Opcjonalnie) Jeśli pracujesz na VM przez SSH i nie masz lokalnej przeglądarki, przekieruj lokalny port w trakcie logowania za pomocą komendy `gcloud compute ssh ... -- -N -L 8090:127.0.0.1:8090`. Zauważ, że standardowy port 8080 jest używany przez panel NiceGUI, dlatego domyślnie używamy portu 8090 (zdefiniowanego w `GOOGLE_OAUTH_REDIRECT_PORT`). Upewnij się, że w konfiguracji OAuth w Google Cloud (Authorized redirect URIs) dodany jest adres `http://localhost:8090/`.
5. Po sukcesie token automatycznie zapisze się w `secrets/google-drive-token.json`. Kolejne wywołania nie będą już prosić o autoryzację.

### Użycie CLI na VM

**Tworzenie klipów (bez uploadu):**
```bash
python scripts/create_claim_clip.py --claim-id 123 --max-size-mb 10
```

**Eksportowanie assetów i upload na Drive:**
```bash
python scripts/export_claim_assets.py --limit 10
python scripts/upload_assets_to_drive.py --pending
```

### Automatic claim media pipeline

Skrypt `process_claim_media.py` jest głównym narzędziem automatyzującym pełen pipeline (eksport JSON/CSV, wycięcie klipu z limitowaniem rozmiaru do --max-size-mb, upload na Google Drive).

Wspiera następujące parametry:
- `--all-claims` – przetwarza wszystkie claimy z bazy, niezależnie od filtrów status/action.
- `--only-without-assets` – przetwarza tylko claimy, które nie mają wygenerowanego ani udostępnionego klipu MP4.
- `--upload` – wykonuje upload wszystkich przygotowanych assetów na Google Drive natychmiast po ich wytworzeniu.
- `--claim-id ID` – przetwarza dokładnie jeden zdefiniowany claim z pominięciem filtrów i limitów.
- `--dry-run` – wykonuje workflow symulowany (bez ściągania, kompresji ani modyfikacji bazy).
- `--output-json` – zwraca wynik w formacie czystego JSON.

Przykłady użycia:

1) Test jednego claima (bez wprowadzania zmian):
```bash
python scripts/process_claim_media.py --claim-id 321 --max-size-mb 10 --dry-run --output-json
```

2) Realne utworzenie i upload jednego claima:
```bash
python scripts/process_claim_media.py --claim-id 321 --max-size-mb 10 --upload --output-json
```

3) Automatyczne przetworzenie wszystkich claimów bez assetów (w jednym uruchomieniu):
```bash
python scripts/process_claim_media.py --all-claims --only-without-assets --max-size-mb 10 --upload --output-json
```

4) Bezpieczny batch po 5 claimów (nieposiadających jeszcze assetów):
```bash
python scripts/process_claim_media.py --all-claims --only-without-assets --limit 5 --max-size-mb 10 --upload --output-json
```

> **TODO:** W przyszłości zostanie to zintegrowane w panelu NiceGUI `apps/jaga_desk.py`, aby pokazywać status assetów, wielkość pliku i przyciski do uploadu.

## Uruchomienie z n8n (Execute Command)

W node **Execute Command** ustaw komendę (dostosuj ścieżkę do swojej VM):

```bash
cd /home/bartek_lepak1234/jaga-intelligence-desk && source .venv/bin/activate && python scripts/discover_youtube.py
```

n8n odbierze stdout jako JSON i może go dalej przetwarzać (np. node
**Code** / **Set** / **IF**).

### Krok 2 w n8n: pobieranie napisów (SSH node)

Po kroku discovery odpal pobieranie napisów (dostosuj ścieżkę do swojej VM):

```bash
bash -lc 'cd /home/bartek_lepak1234/jaga-intelligence-desk && source .venv/bin/activate && python scripts/download_subtitles.py --limit 3'
```

### Krok 3 w n8n: parsowanie VTT (SSH node)

Po kroku pobierania napisów odpal parser:

```bash
bash -lc 'cd /home/bartek_lepak1234/jaga-intelligence-desk && source .venv/bin/activate && python scripts/parse_vtt.py --limit 3'
```

### Krok 4 w n8n: segmentacja transkrypcji (SSH node)

Po parsowaniu VTT odpal segmentację:

```bash
bash -lc 'cd /home/bartek_lepak1234/jaga-intelligence-desk && source .venv/bin/activate && python scripts/segment_transcript.py --limit 3'
```

### Krok 5 w n8n: ekstrakcja claims (SSH node)

Po segmentacji odpal ekstrakcję claims (mock do testów, docelowo Gemini):

```bash
bash -lc 'cd /home/bartek_lepak1234/jaga-intelligence-desk && ./.venv/bin/python scripts/extract_claims.py --limit 3 --provider gemini'
```

## Konfiguracja kanałów

Edytuj `config/channels.yaml`.

Nowy (zalecany) format:

```yaml
channels:
  - id: kanal_sportowy
    name: Kanał Sportowy
    type: general
    active: true
    priority: 9
    sources:
      - kind: videos
        url: "https://www.youtube.com/@Kanal_Sportowy/videos"
        max_latest: 3
      - kind: streams
        url: "https://www.youtube.com/@Kanal_Sportowy/streams"
        max_latest: 3
```

Wsteczna kompatybilność jest zachowana: nadal działa stary format z pojedynczym
`url` i `max_latest`.

Najważniejsze pola:

- `id`, `name`, `type`, `active` — metadane kanału.
- `sources[]` — lista źródeł do sprawdzenia (`videos`, `streams`, ...).
- `sources[].url` — konkretny URL feedu YouTube.
- `sources[].max_latest` — ile najnowszych pozycji pobrać z danego źródła.

### Strategia sources (general)

Rozszerzona lista kanałów w `config/channels.yaml` — bez zalewania bazy krótkimi
materiałami:

| Kanał | Źródła | Uwagi |
|-------|--------|--------|
| Meczyki, Kanał Sportowy, Prawda Futbolu | `streams` | live/podcasty, wyższy `max_latest` — **preferowane** |
| Weszło TV, Tetrycy | `streams` + `videos` | obie sekcje, umiarkowane limity |
| Ćwiąkała, Przegląd, Polsat, PLangier, 365 dni, Superesa | `videos` | redakcja / uploady, niższy `max_latest` |
| TVP Sport | `videos`, `active: false` | wyłączony — zbyt dużo ogólnego szumu (reprezentacja, skróty, inne dyscypliny) |
| Sport.pl | `videos`, `active: false` | wyłączony na start |

Kanały masowe / newsowe (np. TVP Sport) można tymczasowo **wyłączyć** (`active: false`),
gdy generują za dużo szumu. Na tym etapie preferujemy **streamy i formaty publicystyczne**,
gdzie realnie pojawiają się dłuższe fragmenty o Jagiellonii.

Istniejące filmy wyłączonego kanału można ukryć z aktywnej kolejki (bez usuwania rekordów):

```bash
python scripts/hide_channel_videos.py --channel "TVP Sport"
# lub SQL:
# UPDATE videos SET status='ignored' WHERE channel_name='TVP Sport';
```

To ustawia tylko `videos.status`; `transcript_cues`, `transcript_segments` i
`transcript_claims` pozostają nietknięte.

Pole `priority` w YAML służy do dokumentacji redakcyjnej (skrypty discovery
używają `active` i `sources[].max_latest`).

Po zmianie kanałów:

```bash
python scripts/backup_db.py
python scripts/init_db.py
python scripts/discover_youtube.py
```

## Kryteria sukcesu etapu 1

- Pierwsze uruchomienie `discover_youtube.py` dodaje 2–3 filmy do SQLite.
- Drugie uruchomienie nie dodaje duplikatów i pokazuje `new_videos_count: 0`.
- Output jest poprawnym JSON-em do dalszego przetwarzania w n8n.

## Next steps (kolejne etapy – jeszcze NIE zaimplementowane)

- Transkrypcja audio (gdy brak napisów).
- Ekstrakcja claims / tez / opinii (LLM).
- Baza cytatów / tez / opinii dziennikarzy (claims) — w toku (mock + Gemini).
- Generowanie pomysłów na tweety i artykuły.
- RAG + Qdrant / embeddingi.
- Generowanie komend `yt-dlp` do pobierania krótkich klipów.
- Rozpoznawanie speakerów.
