"""C3 risk gate, kill switch and approvals. Plain Python + SQL only — no module
under app/risk may import an LLM provider or make a model call. Limits come from
config/risk.<network>.yaml and nothing else can raise them."""
