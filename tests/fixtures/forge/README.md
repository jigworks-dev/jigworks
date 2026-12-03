# Forge API responses

Response bodies the forge adapters parse, trimmed to the fields that matter plus a few
neighbours, following each forge's REST API documentation (GitHub REST 2022-11-28, GitLab v4,
Forgejo/Gitea v1). Tests replay them with `tests/helpers/replay.py`.

Replace a file with a real captured response when a forge changes shape; keep the old one if
older servers still answer that way.
