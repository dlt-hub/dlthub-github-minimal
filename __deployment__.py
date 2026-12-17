"""Deployment manifest read by `dlthub deploy`.

`dlthub-init` no longer generates this file, but `dlthub deploy` requires it. Left empty, it
deploys the default `dashboard` app. Import your pipelines and notebooks here and list them in `__all__`.
"""

__all__: list[str] = []
