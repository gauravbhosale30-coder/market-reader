# market-reader

Reads public market information (news and newsletter feeds, exchange filings, earnings calls, prices) and writes notes to a
separate private repository. This repository holds code only: no list of what is read, no questions, no results.

- `collect.py <mode>` does the reading. `STORE` points at a folder with `config.yml` (names, sources, limits), `prompts.yml` (questions for the language model) and `data/` (everything written). `example/` shows the shape with made-up companies.
- `run.sh` sends all output to a log file in the store. `save.sh` commits the store.
- `python test_collect.py` checks the code with made-up data and needs no keys.

Keys, as repository secrets: `GEMINI_API_KEY`, `APIFY_API`, and `DATA_REPO_TOKEN` (a fine-grained token for the private repository alone, Contents read and write, with an end date).
