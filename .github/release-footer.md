
---

## Install

**Linux / macOS**

```bash
curl -fsSL https://releases.steerholm.ai/download/latest/install.sh | sudo bash
```

**Windows (PowerShell as an administrator)**

```powershell
irm https://releases.steerholm.ai/download/latest/install.ps1 | iex
```

Already running Steerholm? Run `holm update`. Every archive and script is checksummed (SHA-256) in `checksums.txt`, which is signed with minisign: [Release signatures](https://docs.steerholm.ai/reference/release-signatures) has the public keys and how to check them.
