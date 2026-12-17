"""Deployment manifest read by `dlthub deploy`.

`dlthub-init` no longer generates this file, but `dlthub deploy` requires it. Left empty, it
deploys the default `dashboard` app. Import your pipelines and notebooks here and list them in `__all__`.

The same module deploys to every environment (`prod`, and `staging` when set up). To vary a
deployment, read the environment, for example to schedule a job in production only:

    import dlt
    from dlt.hub import run

    environment = dlt.current.workspace().environment  # "prod" or "staging" (None on a local profile)
    schedule = run.trigger.schedule("0 4 * * *") if environment == "prod" else None

Credentials and limits belong in the profile settings files instead, for example
`[jobs.my_pipeline] limit = 100` in `.dlt/staging-write.config.toml`.
"""

__all__: list[str] = []
