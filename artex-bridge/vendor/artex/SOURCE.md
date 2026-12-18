# Bundled ARTEX MCP server

`bin/artex-mcp-server.exe` is a self-contained Windows amd64 build of the
official MCP stdio server in `cmd/artex-mcp-server` from the ARTEX source
snapshot at `D:\cx\ARTEX`. No source files were modified.

- Upstream: <https://github.com/BaaRai/ARTEX>
- License: GNU Affero General Public License v3.0 (see `LICENSE` here)
- Local source archive: `D:\cx\ARTEX-main.zip`, SHA-256
  `0EF7F89E7DDCA16F69ABB8A0B687C4C4BF7B8AFBEAA245D45EDE9E5EBB1C8A03`
- Build: Go 1.26.11, windows/amd64, `CGO_ENABLED=0`, from the ARTEX source root:

  ```text
  go build -trimpath -ldflags "-s -w" -o artex-mcp-server.exe ./cmd/artex-mcp-server
  ```

- Binary SHA-256: `F3F189ACE7163BD45DB59CFF254320D5C6AF3EBB2C2E3392B2C4F90884B528AC`
- Server identity: `artex-mcp-server` 0.1.0, MCP protocol 2024-11-05
- Server surface: 10 tools (see upstream `MCP_SERVER.md` in this directory);
  no MCP resources or prompts.
- Upstream tests run for this build: `go test ./cmd/artex-mcp-server` (ok).

The unofficial DSH wrapper in this plugin is MIT-licensed; ARTEX and this
bundled server binary remain under AGPL-3.0. ARTEX is a security-testing
platform: use it only on systems you are explicitly authorized to test.
