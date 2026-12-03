# domo-documentation

Read-only Python script that lists the beast modes (formulas) actually used on every card of a Domo App Studio app.

- Prompts for your Domo domain, session cookie (hidden) and app ID.
- Flow: app → pages → cards → v2 card `functions` → beast mode search by id → expression. GET plus one read-only POST (beast mode search); nothing in Domo is modified.
- Outputs `formulas_by_card.csv`, `formulas_by_card.json` and a deduplicated `glossary_unique.csv`.

```
pip install requests
python domo_app_formulas.py
```

Use `--probe <cardId>` to test which card endpoint returns formulas, and `--dump-raw` to save raw responses for debugging. Domo's content endpoints are internal and undocumented, so response shapes may vary by instance.
