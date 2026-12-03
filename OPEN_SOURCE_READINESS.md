# Open-source release checklist

**Status: not approved for public release.** A public URL or source listing does not give
recipients a code license, market-data rights, or audited historical replay.

| Gate | What must happen before release |
| --- | --- |
| Project license | Confirm the rights holder and authorization to release the code. Add the chosen OSI-approved license, package metadata and required third-party notices. This repository does not currently include a project license. |
| Evidence and third-party data | Clear each archived document, quote and packaged fixture for public redistribution. URL accessibility and a provenance hash do not establish permission. The current equity evidence archive contains documents and facts tagged `not_assessed`; do not release its raw Git LFS objects or original private manifest by default. Keep them in the private repository unless expressly cleared. |
| Git history and metadata | Scan all intended refs, tags, prior blobs, Git LFS objects, release assets and shared metadata for credentials, internal pointers, personal details and data. Review commit author metadata and evidence attribution separately from token scans. Rotate any real credential if discovered; a deletion from the latest tree is insufficient. |
| Public release construction | Prefer a clean export from an approved code allowlist into a new public repository. Review package contents too: bundled evidence manifests under `data-lake/src` are separate from the raw archive. Do not strip or rewrite evidence in this private repository to prepare a release. |
| Public claims | Label the demo synthetic. Document source-specific permissions and incomplete coverage. Do not promise production-ready point-in-time replay, provider access, or market-data redistribution as part of the code license. |

## What the demo verifies

The local-only quickstart calls the production cache API with an in-process synthetic source:
an initial two-session request, a wider request that fetches only its missing day, and an
offline replay that must match the cached rows exactly. Storage is temporary, explicitly local,
and independent of Azure settings, `.env`, exchange access and production state.

This is a Python library, so the reproducible CLI transcript is the demo; no application UI or
live market-data service is necessary to try it.

## References

- [GitHub: licensing a repository](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)
- [GitHub: removing sensitive data](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)
- [NSE: data sharing and usage policy](https://betanseapi.nseindia.com/static/market-data/nse-data-policy)
- [Private evidence workflow and packaging rules](dsc-evidences/README.md)
