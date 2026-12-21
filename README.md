# Multi-Site NVR Suite & Diagnostic Wizard (Sanitized Public Edition)

> **Public Portfolio Release:** All real site identifiers, client names, bank numbers, VPN IPs, passwords, and operational reports have been stripped and replaced with generic demo placeholders.

Lightweight Linux **NVR Gateway**, **1-Click Integration Wizard**, and **Web Monitoring Dashboard** designed for multi-site IP camera deployments on low-spec hardware (Ubuntu 24.04 LTS / Debian 13).

## Key Highlights
- **1-Click Diagnostic & Setup Wizard (`wizard/`):** Hardware/storage/port diagnostics, multi-brand ONVIF & RTSP auto-discovery, dual-stream (Main/Sub-stream) provisioning, and optional **MikroTik RouterOS v7 REST API** static DHCP reservation (`/rest/ip/dhcp-server/lease`).
- **Optimized Local Web NVR (`nvr-web/`):** MediaMTX dual-stream gateway (local WebRTC + HTTPS-friendly Low-Latency HLS), round-robin keyframe grid, PTZ controls, timeline playback, and photo evidence snapshots.
- **Hierarchical RBAC (8 Roles) & Forensic Audit Log:** 3-tier privilege ceiling, instant account freeze/rolling, CSRF protection, RTSP credential redaction, and append-only `0o600` audit logging with CSV export.
- **Multi-Tier Storage & Adaptive Retention:** Automated multi-mount disk discovery (`/mnt/nvr_data*`), CPU load-guarded archive compression, and throttled `rclone` cloud archival architecture.
- **Automated Verification:** Comprehensive `pytest` suite under `tests/test_suite.py`.

## Quickstart (Ubuntu / Debian)
```bash
bash install-ubuntu.sh
```
