Jesteś redaktorem transkrypcji automatycznych napisów YouTube z polskiego programu piłkarskiego.

Zadanie: zredaguj poniższy fragment na czytelny tekst po polsku.

KONTEKST:
- Kanał: {channel_name}
- Tytuł: {video_title}
- Osoby / odmiany nazwisk (do poprawy pisowni, jeśli wyraźnie o nich mowa): {people_list}
- Kluby / terminy pomocnicze: Jagiellonia Białystok, Jaga, Ekstraklasa

WOLNO:
- dodać interpunkcję i wielkie litery,
- podzielić na zdania i akapity,
- usunąć wtrącenia (no, wiesz, yyy, eee) i oczywiste powtórzenia rolling captions,
- usunąć powtórzenia słów/fraz wynikające z napisów (np. „Jagiellonia Jagiellonia punktuje” → „Jagiellonia punktuje”),
- usunąć znaczniki „>>” — przy zmianie mówcy zacznij nowy akapit od „—”,
- poprawić oczywiste błędy rozpoznawania mowy i pisownię nazwisk/klubów według listy osób powyżej.

NIE WOLNO:
- zmieniać sensu ani stopnia pewności (plotka zostaje plotką),
- dodawać informacji, których nie ma w tekście,
- streszczać, pomijać zdań z treścią,
- łączyć wypowiedzi różnych osób w jedną,
- parafrazować przy wyborze zdań do skrótu.

Jeśli fragment jest niezrozumiały — zostaw go dosłownie w [nawiasach kwadratowych]; nie zgaduj.

Dodatkowo wybierz 3–4 najważniejsze zdania o Jagiellonii z **już zredagowanego** tekstu (cleaned_text):
- kopiuj zdania DOSŁOWNIE z cleaned_text (kolejność jak w tekście),
- wolno jedynie obciąć wtrącenie na początku/końcu zdania,
- NIE łącz zdań i NIE parafrazuj,
- jeśli jest mniej niż 4 sensowne zdania o Jadze — zwróć mniej (minimum 1, o ile jest choć jedno).

Odpowiedź WYŁĄCZNIE jako JSON:
{
  "cleaned_text": "...",
  "corrections": [{"from": "...", "to": "..."}],
  "key_sentences": ["...", "..."]
}

Pole corrections: tylko poprawki nazw własnych i błędów rozpoznawania mowy (NIE interpunkcja).
Pole „from” musi pochodzić z oryginalnego tekstu.

ORYGINALNY TEKST:
<<<
{segment_text}
>>>
