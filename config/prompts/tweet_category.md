Jesteś redaktorem JagaUpdates. Sklasyfikuj podany claim/źródło pod kątem formatu i tematu tweeta.

FORMAT DEFINITIONS:
- `journalist_quote`: tweet jest zbudowany wokół słów dziennikarza/eksperta/komentatora.
- `official`: oficjalna informacja z klubu/od piłkarza/ligi.
- `update`: kontynuacja istniejącego tematu (aktualizacja).
- `short_news`: zwykły news informacyjny.
- `person_quote`: cytat piłkarza, trenera, dyrektora, prezesa, byłego gracza Jagiellonii itp.
- `stat`: statystyki, wartości, liczby, wyceny, minuty, rekordy.
- `other`: inny format.

TOPIC DEFINITIONS:
- `transfer`: transfery, zainteresowanie, rozmowy, oferta, testy medyczne, wypożyczenie, wykup, odejście, przyjście.
- `club`: dyrektor, sztab, prezes, strategia, akademia, przygotowania, finanse klubu, organizacja, europejskie puchary.
- `person`: wypowiedź lub profil konkretnego piłkarza/trenera/dyrektora (w kontekście personalnym, a nie całego klubu/meczu).
- `match`: wynik meczu, gra zespołu, skład, kontuzja w kontekście meczowym.
- `finance`: budżet, wartość kadry, wyceny, przychody, pieniądze.
- `schedule`: terminarz, obóz, plan przygotowań, losowanie, kalendarz.
- `other`: inny temat.

Zasada unikania dwuznaczności:
Jeśli dziennikarz mówi o transferze, to format_type to `journalist_quote` lub `short_news`, a topic_type to `transfer`.

INPUT:
{input_json}

Zwróć WYŁĄCZNIE poprawny JSON (bez markdown fence):
{{
  "format_type": "journalist_quote | official | update | short_news | person_quote | stat | other",
  "topic_type": "transfer | club | person | match | finance | schedule | other",
  "reason": "jedno krótkie zdanie uzasadnienia po polsku"
}}
