"""The review console (architecture §20; requirements D11, FR-20 to FR-22, NFR-9).

A process of its own and a client of the public API, nothing more. It imports only this package,
`signing` and `schemas/` (architecture §3.2); EV-15 enforces that.
"""
