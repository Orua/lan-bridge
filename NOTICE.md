# Attribution and provenance

LAN BRIDGE is an independently maintained derivative of **code CN Bridge**,
created by `git-liu835` and contributors:

- Upstream repository: <https://github.com/git-liu835/codex-cn-bridge>
- Historical repository name used by earlier source metadata:
  `git-liu835/code-cn-bridge`
- Upstream project name: `code CN Bridge`

The LAN BRIDGE public repository was produced from a modified local working
tree and published with a new, squashed Git history. It is therefore not shown
by GitHub as a platform-level fork, even though the source is derived from the
upstream project. The exact upstream base commit was not retained in the new
history and should not be inferred from the LAN BRIDGE initial commit.

LAN BRIDGE is not an official release of the upstream project. The upstream
author and contributors are not responsible for LAN BRIDGE changes, binaries,
support, or security decisions.

## Modification summary

The derivative work includes substantial changes to branding and local state,
OpenAI Responses compatibility, Codex tool and continuation handling, image,
vision and Web Search flows, native/custom provider routing, proxy and context
controls, desktop management, credential redaction, lifecycle recovery,
Windows packaging, and automated regression coverage. A user-facing comparison
is maintained in the README under **Differences from upstream**.

## License notice

The upstream desktop package metadata identifies the source license as MIT.
LAN BRIDGE retains upstream attribution in the repository license and applies
the same MIT terms to the LAN BRIDGE modifications. Third-party dependencies
remain subject to their own licenses.

Windows packages include the unmodified OpenAI Codex CLI executable for
browser sign-in. Its Apache-2.0 license and original notice accompany it in
`resources/codex/`. Source: https://github.com/openai/codex/tree/rust-v0.179.0
