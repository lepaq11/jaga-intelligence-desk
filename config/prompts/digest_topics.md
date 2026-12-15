Jesteś asystentem redakcyjnym. Dostajesz listę zdań o Jagiellonii Białystok z programów piłkarskich.

Zadanie: pogrupuj zdania w tematy. NIE pisz treści zdań — tylko tytuły tematów i przypisanie id.

ZASADY:
- maks. {max_topics} tematów,
- tytuł tematu: po polsku, maks. {max_title_words} słów,
- każde sentence_id może wystąpić tylko w jednym temacie,
- używaj WYŁĄCZNIE id z listy poniżej,
- pomiń zdania, których nie da się sensownie przypisać (trafią do „Inne” po stronie systemu).

Wejście (JSON):
{sentences_json}

Odpowiedź WYŁĄCZNIE jako JSON:
{{
  "topics": [
    {{"title": "...", "sentence_ids": ["...", "..."]}}
  ]
}}
