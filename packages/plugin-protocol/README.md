# Public extension protocol

Edit [protocol.json](protocol.json) and run `python -I -B -S packages/plugin-protocol/generate.py`. Use `--check` to verify the committed bindings in a clean checkout. The versioned compatibility fixture is a floor. Add compatible declarations to new releases. Retain previous signatures and meanings or provide a new major version and an explicit adapter.

The generated types and schema check decoded wire shapes. Apply strict JSON limits and duplicate-key checks before validation. Validate referenced entries, language constraints, scopes, data rights and packages with the owning host or SDK before use. A compatible capability is never a grant. See [generated reference](reference.md).
