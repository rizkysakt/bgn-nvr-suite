"""Comprehensive test suite for BGN NVR Suite (Slice 1: DB, Document Engine, PDF Layout, API)."""
from pathlib import Path

from fastapi.testclient import TestClient

from wizard.app import app, generate_mediamtx_yml, get_system_diagnostics
from wizard.db import (
    build_demo_site_b_seed,
    export_inventory_index,
    get_kitchen_full,
    init_db,
    list_kitchens,
    load_policy,
    update_payment_status,
    upsert_kitchen,
)
from wizard.doc_engine import (
    build_topology_tree,
    compute_storage_estimates,
    format_date_id,
    format_idr,
    generate_kitchen_documents,
    render_handover_html,
    render_invoice_html,
    terbilang_rupiah,
)


def test_diagnostics_returns_expected_keys():
    diag = get_system_diagnostics()
    assert "os" in diag
    assert "ram_total_gb" in diag
    assert "disks" in diag
    assert "ports" in diag
    assert "detected_subnet" in diag and len(diag["detected_subnet"].split(".")) == 3


def test_generate_mediamtx_yml_dual_stream():
    cams = [
        {"name": "cam_01", "main_url": "rtsp://192.168.1.133:554/live/ch00_0", "sub_url": "rtsp://192.168.1.133:554/live/ch00_1"},
        {"name": "cam_02", "main_url": "rtsp://192.168.1.134:554/live/ch00_0", "sub_url": None},
    ]
    yml = generate_mediamtx_yml(cams, "/mnt/data/rekaman_cctv")
    assert "cam_01:" in yml
    assert "cam_01_sub:" in yml
    assert "cam_02_sub:" in yml
    assert "scale=640:-2" in yml


def test_terbilang_and_formatters():
    assert terbilang_rupiah(0) == "Nol Rupiah"
    assert terbilang_rupiah(1_700_000) == "Satu Juta Tujuh Ratus Ribu Rupiah"
    assert terbilang_rupiah(2_000_000) == "Dua Juta Rupiah"
    assert terbilang_rupiah(2_200_000) == "Dua Juta Dua Ratus Ribu Rupiah"
    assert terbilang_rupiah(11_550_000) == "Sebelas Juta Lima Ratus Lima Puluh Ribu Rupiah"
    assert format_idr(2_000_000) == "Rp 2.000.000"
    assert format_date_id("2026-12-15") == "15 Desember 2026"


def test_topology_tree_respects_max_a4_line_width():
    policy = load_policy()
    max_chars = int(policy["pdf_layout"]["topology_max_line_chars"])
    seed = build_demo_site_b_seed()
    seed["router_name"] = "Router Enterprise Super Panjang Sekali Untuk Pengujian Pembungkusan Baris"
    seed["tunnel_url"] = "https://demo.example.com"
    tree = build_topology_tree(seed, max_line_chars=max_chars)
    lines = tree.splitlines()
    assert len(lines) >= 10
    longest = max(len(line) for line in lines)
    assert longest <= max_chars, f"Topology line exceeded {max_chars} chars: {longest}"


def test_storage_estimates_are_dynamic_from_policy():
    policy = load_policy()
    seed = build_demo_site_b_seed()
    est = compute_storage_estimates(seed, policy)
    assert est["prio_cams"] == 8
    assert est["ondemand_cams"] == 4
    assert est["est_days_sub"] > est["est_days_active"] > 0
    assert est["need_30d_main_gb"] > est["need_30d_sub_gb"] > 0


def test_multi_kitchen_db_and_per_kitchen_pdf_generation(tmp_path: Path):
    db_file = tmp_path / "test_suite.db"
    reports_dir = tmp_path / "reports"
    init_db(db_file)

    k1 = upsert_kitchen(build_demo_site_b_seed(), db_path=db_file)
    assert k1["sppg_id"] == "DEMO0002"
    assert k1["camera_count"] == 12
    assert k1["folder_name"] == "003_DEMO0002_SPPG_demo_site_b_3"

    k2 = upsert_kitchen(
        {
            "sppg_id": "TEST004X",
            "kitchen_name": "SPPG Tarakan Tengah 4",
            "owner_name": "Demo Owner",
            "ka_sppg": "Budi Santoso",
            "ka_sppg_email": "budi@example.com",
            "local_ip": "192.168.10.20",
            "tier1_total_gb": 100.0,
            "tier1_free_gb": 90.0,
            "cameras": [
                {"cam_path": "cam_01", "ip": "192.168.10.101", "mac": "aa:bb:cc:dd:ee:01", "main_url": "rtsp://192.168.10.101:554/live/ch00_1"},
                {"cam_path": "cam_02", "ip": "192.168.10.102", "mac": "aa:bb:cc:dd:ee:02", "main_url": "rtsp://192.168.10.102:554/live/ch00_1"},
            ],
        },
        db_path=db_file,
    )
    assert k2["seq_no"] == 4
    assert k2["folder_name"] == "004_TEST004X_SPPG_Tarakan_Tengah_4"
    assert len(list_kitchens(db_file)) == 2

    res1 = generate_kitchen_documents("DEMO0002", reports_dir=reports_dir, db_path=db_file)
    res2 = generate_kitchen_documents("TEST004X", reports_dir=reports_dir, db_path=db_file)
    assert Path(res1["folder"]) != Path(res2["folder"])
    assert res1["handover"]["pdf_ok"] is True
    assert res1["invoice"]["pdf_ok"] is True
    assert 5 <= res1["handover"]["pages"] <= 6, f"Expected 5-6 pages, got {res1['handover']['pages']}"
    assert res1["invoice"]["pages"] == 1, f"Expected 1 page invoice, got {res1['invoice']['pages']}"

    assert update_payment_status("DEMO0002", "Lunas", db_path=db_file) is True
    k1_after = get_kitchen_full("DEMO0002", db_path=db_file)
    assert k1_after is not None and k1_after["payment_status"] == "Lunas"

    idx_files = export_inventory_index(reports_dir=reports_dir, db_path=db_file)
    csv_text = Path(idx_files["csv"]).read_text(encoding="utf-8")
    assert "DEMO0002" in csv_text and "TEST004X" in csv_text


def test_wizard_http_routes_and_templates():
    client = TestClient(app)
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "BGN NVR Suite" in r_home.text
    assert "Dokumen Serah Terima" in r_home.text

    r_diag = client.get("/api/diagnostics")
    assert r_diag.status_code == 200
    assert "cpu_cores" in r_diag.json()

    r_k = client.get("/api/kitchens")
    assert r_k.status_code == 200
    assert r_k.json()["count"] >= 1

    r_h = client.get("/handover?sppg_id=DEMO0002")
    assert r_h.status_code == 200
    assert "38:54:f5:18:50:c9" in r_h.text
    assert "e4944b44-a50f-4ba0-a44c-934545defc3a" in r_h.text
    assert "overflow-x: auto" not in r_h.text

    r_i = client.get("/invoice?sppg_id=DEMO0002")
    assert r_i.status_code == 200
    assert "0000 000000" in r_i.text
    assert "Dua Juta Rupiah" in r_i.text
    assert "Demo Owner" in r_i.text

    r_404 = client.get("/handover?sppg_id=NONEXISTENT999")
    assert r_404.status_code == 404

    r_scan = client.get("/api/storage/scan")
    assert r_scan.status_code == 200
    scan_data = r_scan.json()
    assert "candidates" in scan_data and "protected" in scan_data
    assert "current_est_days" in scan_data

    r_plan = client.post(
        "/api/storage/plan",
        json={"action": "mount_overflow", "target": "/dev/sda5", "mountpoint": "/mnt/nvr_data", "fstype": "ntfs"},
    )
    assert r_plan.status_code == 200
    assert r_plan.json()["destructive"] is False
    assert "fstab.bak" in " ".join(r_plan.json()["commands"])


def test_generate_mediamtx_yml_hybrid_and_anti_v380_timeout():
    cams = [
        {"name": f"cam_{i:02d}", "main_url": f"rtsp://192.168.1.{130+i}:554/live/ch00_0", "sub_url": f"rtsp://192.168.1.{130+i}:554/live/ch00_1"}
        for i in range(1, 11)
    ]
    yml = generate_mediamtx_yml(cams, "/mnt/data/rekaman_cctv", record_profile="sub")
    assert "-allowed_media_types video" in yml
    assert "-c:a aac -b:a 32k" in yml
    assert "sourceProtocol:" not in yml
    # Verify empty-password RTSP normalization (rtsp://admin@host -> rtsp://admin:@host)
    yml_empty = generate_mediamtx_yml(
        [{"name": "cam_x", "brand": "hikvision", "main_url": "rtsp://admin@192.168.1.3:554/h264/ch1/main/av_stream"}],
        "/mnt/data/rekaman_cctv",
    )
    assert "rtsp://admin:@192.168.1.3:554/h264/ch1/main/av_stream" in yml_empty
    assert "rtspTransport: tcp" in yml_empty
    assert "cam_01:\n    runOnInit:" in yml
    assert "cam_08:\n    runOnInit:" in yml
    assert "cam_09:\n    runOnDemand:" in yml
    assert "ch00_1" in yml
    assert "cam_01_sub:\n    record: no" in yml


def test_storage_manager_classifies_demo_site_b_layout_and_protects_os(tmp_path: Path):
    from wizard.storage_manager import (
        enroll_overflow_directory,
        parse_lsblk_inventory,
        parse_parted_free_output,
        parse_windows_storage_json,
    )

    gb = 1024**3
    lsblk_mock = {
        "blockdevices": [
            {
                "name": "sda",
                "path": "/dev/sda",
                "size": 256 * gb,
                "type": "disk",
                "rm": False,
                "tran": "sata",
                "children": [
                    {"name": "sda1", "path": "/dev/sda1", "size": 84 * gb, "type": "part", "fstype": "ntfs", "label": "Windows", "mountpoint": None},
                    {"name": "sda2", "path": "/dev/sda2", "size": 1024, "type": "part", "fstype": None, "parttype": "0x5", "mountpoint": None},
                    {"name": "sda3", "path": "/dev/sda3", "size": 1 * gb, "type": "part", "fstype": "vfat", "mountpoint": "/boot/efi"},
                    {"name": "sda4", "path": "/dev/sda4", "size": 15 * gb, "type": "part", "fstype": "ext4", "mountpoint": "/"},
                    {"name": "sda5", "path": "/dev/sda5", "size": 69 * gb, "type": "part", "fstype": "ntfs", "label": "Data", "mountpoint": None},
                    {"name": "sda6", "path": "/dev/sda6", "size": 69 * gb, "type": "part", "fstype": "ext4", "label": "bgn-data", "mountpoint": "/mnt/data"},
                    {"name": "sda7", "path": "/dev/sda7", "size": 20 * gb, "type": "part", "fstype": None, "mountpoint": None},
                ],
            }
        ]
    }
    parted_mock = (
        "BYT;\n"
        "/dev/sda:256000000000B:scsi:512:512:msdos:ATA SSD:;\n"
        f"1:1048576B:{200*gb}B:{200*gb}B:ext4::;\n"
        f"1:{200*gb}B:{250*gb}B:{50*gb}B:free;\n"
    )
    gaps = parse_parted_free_output("/dev/sda", parted_mock, min_pool_gb=8.0)
    assert len(gaps) == 1 and gaps[0]["category"] == "unallocated_space"

    items = parse_lsblk_inventory(lsblk_mock, "/mnt/data/rekaman_cctv", [], min_pool_gb=8.0, unallocated_gaps=gaps)
    by_dev = {i["id"]: i for i in items}
    assert by_dev["/dev/sda3"]["category"] == "protected_system"
    assert by_dev["/dev/sda4"]["category"] == "protected_system"
    assert by_dev["/dev/sda5"]["category"] == "unmounted_partition"
    assert by_dev["/dev/sda5"]["action"] == "mount_overflow"
    assert by_dev["/dev/sda6"]["category"] == "active_tier1"
    assert by_dev["/dev/sda7"]["category"] == "unformatted_partition"
    assert by_dev["/dev/sda7"]["action"] == "format_and_mount"

    # Regression test: whole-disk ext4 mounted at /mnt/data (e.g. VirtualBox /dev/sdb without partitions)
    # must be classified as active_tier1, NEVER unformatted_partition!
    whole_disk_mock = {
        "blockdevices": [
            {"name": "sdb", "path": "/dev/sdb", "size": 84 * gb, "type": "disk", "fstype": "ext4", "label": "bgn-data", "mountpoint": "/mnt/data"},
            {"name": "sdc", "path": "/dev/sdc", "size": 500 * gb, "type": "disk", "fstype": None, "mountpoint": None},
        ]
    }
    wd_items = {i["id"]: i for i in parse_lsblk_inventory(whole_disk_mock, "/mnt/data/rekaman_cctv", [], min_pool_gb=8.0)}
    assert wd_items["/dev/sdb"]["category"] == "active_tier1"
    assert wd_items["/dev/sdc"]["category"] == "unformatted_partition"

    # Windows classification test
    win_items = parse_windows_storage_json(
        [
            {"DriveLetter": "C", "FileSystem": "NTFS", "Size": 120 * gb, "SizeRemaining": 40 * gb, "DriveType": "Fixed"},
            {"DriveLetter": "D", "FileSystem": "NTFS", "Size": 250 * gb, "SizeRemaining": 200 * gb, "DriveType": "Fixed"},
        ],
        [{"Number": 1, "FriendlyName": "HDD Data", "BusType": "SATA", "Size": 500 * gb, "LargestFreeExtent": 150 * gb}],
        active_tier1_dir="C:\\bgn_rekaman",
        active_overflow_dirs=[],
        min_pool_gb=8.0,
    )
    cats = {i["id"]: i["category"] for i in win_items}
    assert cats["C:\\"] == "active_tier1"
    assert cats["D:\\"] == "ready_mounted"
    assert cats["unallocated:disk1"] == "unallocated_space"

    # Non-destructive enroll test
    ov_mount = tmp_path / "disk_d"
    ov_mount.mkdir()
    cfg_file = tmp_path / "nvr_config.json"
    enr = enroll_overflow_directory(str(ov_mount), config_path=cfg_file)
    assert enr["ok"] is True
    assert Path(enr["overflow_dir"]).is_dir()
    assert enr["overflow_dir"] in enr["overflow_dirs"]


def test_storage_provision_rejects_protected_system_partition():
    client = TestClient(app)
    r_no_confirm = client.post("/api/storage/provision", json={"action": "mount_overflow", "target": "/dev/sda5", "confirm": False})
    assert r_no_confirm.status_code == 400

    r_root = client.post(
        "/api/storage/provision",
        json={"action": "format_and_mount", "target": "/", "confirm": True, "confirm_target": "/"},
    )
    assert r_root.status_code in (400, 403)


def test_nvr_web_dual_stream_pairing_and_cross_platform():
    import importlib.util

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cmd = mod.build_ffmpeg_cmd("rtsp://192.168.1.133:554/live/ch00_1")
    assert "-allowed_media_types video" in cmd
    assert "-nostdin" in cmd

    cfg_items = [
        {"name": "cam_01", "runOnInit": "ffmpeg -i rtsp://192.168.1.133:554/live/ch00_0"},
        {"name": "cam_01_sub", "runOnDemand": "ffmpeg -i rtsp://192.168.1.133:554/live/ch00_1"},
        {"name": "cam_02", "runOnDemand": "ffmpeg -i rtsp://192.168.1.134:554/live/ch00_0"},
        {"name": "all_others"},
    ]
    live_map = {"cam_01": {"ready": True, "bytesReceived": 12345}, "cam_01_sub": {"ready": True}}
    paired = mod.pair_dual_stream_paths(cfg_items, live_map)
    assert len(paired) == 2
    assert paired[0]["name"] == "cam_01"
    assert paired[0]["has_sub"] is True
    assert paired[0]["sub_path"] == "cam_01_sub"
    assert paired[1]["name"] == "cam_02"
    assert paired[1]["has_sub"] is False

    disk = mod.get_disk_info(paired)
    assert "est_days" in disk and "daily_gb" in disk and "tiers" in disk
    assert "unused_storage_gb" in disk


def test_onvif_arp_mac_parser_and_multibrand_profiles():
    from wizard.onvif_discover import MULTI_BRAND_RTSP_PROFILES, parse_arp_output

    sample = (
        "192.168.1.133 dev wlp3s0 lladdr 38:54:f5:18:50:c9 REACHABLE\n"
        "  192.168.1.134         5c-4e-ee-6a-23-5f     dynamic\n"
    )
    macs = parse_arp_output(sample)
    assert macs["192.168.1.133"] == "38:54:f5:18:50:c9"
    assert macs["192.168.1.134"] == "5c:4e:ee:6a:23:5f"
    brands = " ".join(b for b, _, _ in MULTI_BRAND_RTSP_PROFILES)
    for expected in ("V380", "Hikvision", "Dahua", "Ezviz", "Tapo"):
        assert expected in brands


def test_nvr_web_persistent_sessions_labels_kiosk_and_bgn_health(tmp_path: Path):
    import importlib.util

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_s3", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mod.SESSIONS_FILE = tmp_path / "sessions.json"
    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.SESSIONS.clear()

    tok, ttl = mod.create_session()
    assert ttl >= 86400 * 30
    assert mod.SESSIONS_FILE.is_file()
    # Simulate process restart: clear memory and verify reload from sessions.json
    mod.SESSIONS.clear()
    assert mod.validate_session(tok) is True
    mod.revoke_session(tok)
    assert mod.validate_session(tok) is False

    # Human-readable camera labels without changing RTSP path
    mod.save_settings({"camera_labels": {"cam_01": "Area Masak Utama"}})
    paired = mod.pair_dual_stream_paths(
        [{"name": "cam_01", "runOnInit": "ffmpeg -i rtsp://192.168.1.133:554/live/ch00_0"}],
        {"cam_01": {"ready": True}},
    )
    assert paired[0]["name"] == "cam_01"
    assert paired[0]["display_name"] == "Area Masak Utama"

    bgn = mod.get_bgn_health(force=True)
    for k in ("vpn_ok", "vpn_ip", "agent_ok", "agent_state", "sipgn_total"):
        assert k in bgn

    # Regression test: non-root PermissionError on Path.is_file() for /var/lib/onvif-agent must NOT crash
    orig_is_file = Path.is_file
    def _deny_onvif(self):
        if "onvif-agent" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return orig_is_file(self)
    Path.is_file = _deny_onvif
    try:
        bgn_perm = mod.get_bgn_health(force=True)
        assert "agent_ok" in bgn_perm and "vpn_ok" in bgn_perm
    finally:
        Path.is_file = orig_is_file

    # Verify Dedicated-NVR Kiosk UX elements exist in nvr-web/index.html
    html = (Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html")).read_text(encoding="utf-8")
    for needle in ("nvr-wall", "nvr-clean-cards", "F11", "ESC", "wakeLock", "kiosk-autologin", "renameCameraLabel"):
        assert needle in html


def test_wizard_pty_runner_kiosk_247_services_and_backup_zip(tmp_path: Path):
    import io
    import zipfile
    import pytest
    from wizard.app import (
        build_bgn_install_plan,
        build_kiosk_247_script,
        build_systemd_units,
        build_windows_service_commands,
        run_command_in_pty,
    )

    plan = build_bgn_install_plan("DEMO0002", "operator@example.com", "abc_123.token")
    assert plan["sppg_id"] == "DEMO0002"
    assert "install/abc_123.token" in plan["agent_cmd"]

    with pytest.raises(ValueError):
        build_bgn_install_plan("DEMO0002", "bad;rm -rf /", "")
    with pytest.raises(ValueError):
        build_bgn_install_plan("DEMO0002", "ok@example.com", "tok;whoami")

    # Empirical PTY test reading directly from /dev/tty
    rc, out = run_command_in_pty(
        ["bash", "-c", 'read -r -p "SPPG ID: " a </dev/tty; read -r -p "Email: " b </dev/tty; echo "GOT:$a|$b"'],
        responses=["DEMO0002", "test@bgn.go.id"],
        timeout=15,
    )
    assert rc == 0
    assert "GOT:DEMO0002|test@bgn.go.id" in out

    # Kiosk 24/7 scripts (Linux & Windows)
    lin_kiosk = build_kiosk_247_script("Linux", target_user="sppgDemo Site B")
    assert lin_kiosk["ok"] is True
    assert "sleep.target" in lin_kiosk["script"]
    assert "SystemMaxUse=200M" in lin_kiosk["script"]
    assert "lock-enabled false" in lin_kiosk["script"]
    assert "bgn-nvr-kiosk.desktop" in lin_kiosk["script"]
    assert "AutomaticLogin=" in lin_kiosk["script"]
    assert "custom.conf.bak" in lin_kiosk["script"]

    win_kiosk = build_kiosk_247_script("Windows")
    assert win_kiosk["ok"] is True
    assert "powercfg /change monitor-timeout-ac 0" in win_kiosk["script"]
    assert "ScreenSaverIsSecure" in win_kiosk["script"]
    assert "BGN-NVR-Kiosk.cmd" in win_kiosk["script"]

    # Power-loss resilient systemd & Windows services
    units = build_systemd_units(tmp_path, tmp_path / "mediamtx.generated.yml", "sppgDemo Site B")
    assert "StartLimitIntervalSec=0" in units["mediamtx.service"]
    assert "StartLimitIntervalSec=0" in units["nvr-web.service"]
    assert "NVR_POLICY=" in units["nvr-web.service"]

    win_nssm = build_windows_service_commands(tmp_path, tmp_path / "mediamtx.generated.yml", nssm_exe="C:\\nssm.exe")
    assert any("BGNMediaMTX" in c and "nssm.exe" in c for c in win_nssm)
    win_sch = build_windows_service_commands(tmp_path, tmp_path / "mediamtx.generated.yml", nssm_exe=None)
    assert any("schtasks /Create" in c for c in win_sch)

    # 1-Click .zip Backup Export HTTP endpoint
    client = TestClient(app)
    r_zip = client.get("/api/backup/export")
    assert r_zip.status_code == 200
    assert "application/zip" in r_zip.headers["content-type"]
    with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
        names = set(zf.namelist())
        assert "MANIFEST.json" in names
        assert "policy_state.json" in names
        assert "data/bgn_suite.db" in names


def test_optional_handover_proof_photo_appendix_and_validation(tmp_path: Path):
    import base64
    from wizard.db import update_handover_proof

    db_file = tmp_path / "proof.db"
    init_db(db_file)
    upsert_kitchen(build_demo_site_b_seed(), db_path=db_file)

    # Valid 1x1 PNG
    tiny_png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    img_path = tmp_path / "bukti.png"
    img_path.write_bytes(tiny_png)

    assert update_handover_proof("DEMO0002", str(img_path), "deadbeef" * 8, "2026-12-15 10:00:00", db_path=db_file)
    k = get_kitchen_full("DEMO0002", db_path=db_file)
    assert k is not None
    html = render_handover_html(k)
    assert "Lampiran Verifikasi Serah Terima Digital" in html
    assert "data:image/png;base64," in html
    assert ("deadbeef" * 8) in html

    client = TestClient(app)
    r_bad_ext = client.post("/api/kitchens/DEMO0002/proof", files={"file": ("evil.txt", b"hello", "text/plain")})
    assert r_bad_ext.status_code == 400
    r_404 = client.post("/api/kitchens/MISSING999/proof", files={"file": ("ok.png", tiny_png, "image/png")})
    assert r_404.status_code == 404


def test_vm_provisioner_iso9660_joliet_cloud_init_and_security(tmp_path: Path):
    import base64
    import re
    import shutil
    import subprocess
    import pytest
    from wizard.vm_provisioner import (
        build_cloud_init_user_data,
        create_nocloud_seed_iso,
        generate_vm_mac,
        validate_vm_inputs,
    )

    # Validation & injection defense
    v = validate_vm_inputs("DEMO0002", "kasppg@bgn.go.id", "tok_123.abc", "bgnadmin", "ChangeMe123!")
    assert v["sppg_id"] == "DEMO0002" and v["hostname"] == "DEMO0002"
    with pytest.raises(ValueError):
        validate_vm_inputs("AB", "kasppg@bgn.go.id")
    with pytest.raises(ValueError):
        validate_vm_inputs("DEMO0002", "bad;rm -rf /@x.com")
    with pytest.raises(ValueError):
        validate_vm_inputs("DEMO0002", "ok@bgn.go.id", "tok;whoami")

    # Deterministic locally-administered MAC (02:42:47:...)
    m1 = generate_vm_mac("DEMO0002")
    m2 = generate_vm_mac("DEMO0002")
    assert m1 == m2
    assert m1["mac_vbox"].startswith("024247") and len(m1["mac_vbox"]) == 12
    assert m1["mac_colon"].startswith("02:42:47:")

    # Cloud-init user-data & embedded firstboot script bash -n syntax check
    ud = build_cloud_init_user_data("DEMO0002", "SPPG Demo Site B", "kasppg@bgn.go.id", "tok123")
    assert ud.startswith("#cloud-config\n")
    assert "avahi-daemon" in ud
    m = re.search(r"content:\s+([A-Za-z0-9+/=]+)", ud)
    assert m
    script = base64.b64decode(m.group(1)).decode("utf-8")
    r_sh = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
    assert r_sh.returncode == 0, r_sh.stderr
    assert "mkfs.ext4 -F -L bgn-data" in script
    assert "_execute_bgn_install_linux" in script

    # Generate real seed.iso & verify ISO-9660 + Joliet volume descriptors
    iso_path = tmp_path / "seed.iso"
    res = create_nocloud_seed_iso(
        out_path=iso_path,
        sppg_id="TEST005",
        kitchen_name="SPPG Test 5",
        email="kasppg@bgn.go.id",
        include_suite_dir=Path("/home/rsakti/bgn-nvr-suite"),
    )
    assert res["ok"] is True and res["suite_bundled"] is True
    assert res["volume_id"] == "cidata"
    assert set(res["files"]) == {"meta-data", "user-data", "suite.zip"}

    raw_iso = iso_path.read_bytes()
    assert len(raw_iso) % 2048 == 0
    # PVD at sector 16 (offset 32768), Joliet SVD at sector 17 (offset 34816)
    assert raw_iso[16 * 2048 : 16 * 2048 + 6] == b"\x01CD001"
    assert raw_iso[16 * 2048 + 40 : 16 * 2048 + 46] == b"cidata"
    assert raw_iso[17 * 2048 : 17 * 2048 + 6] == b"\x02CD001"
    assert raw_iso[17 * 2048 + 88 : 17 * 2048 + 91] == b"%/E"

    if shutil.which("blkid"):
        r_blk = subprocess.run(["blkid", str(iso_path)], capture_output=True, text=True, timeout=10)
        assert 'LABEL="cidata"' in r_blk.stdout and 'TYPE="iso9660"' in r_blk.stdout

    # Privacy guarantee: suite.zip must NEVER leak other kitchens' SQLite DB or confidential PDF reports
    import io, zipfile
    from wizard.vm_provisioner import build_clean_suite_zip_bytes
    sz_bytes = build_clean_suite_zip_bytes(Path("/home/rsakti/bgn-nvr-suite"))
    with zipfile.ZipFile(io.BytesIO(sz_bytes), "r") as zf:
        leaked = [n for n in zf.namelist() if "/data/" in n or "/reports/" in n or n.endswith(".db")]
        assert leaked == [], f"Privacy leak in suite.zip: {leaked}"


def test_install_windows_ps1_auto_vm_bridged_contract():
    ps = Path("/home/rsakti/bgn-nvr-suite/install-windows.ps1").read_text(encoding="utf-8")
    required_tokens = [
        "Oracle.VirtualBox",
        "wizard.vm_provisioner",
        "Select-BridgedAdapter",
        "Select-VmStorageDir",
        "Find-OfflineOvaCache",
        "Verify-OvaSha256",
        "BGN-NVR-VM-AutoStart",
        "--nic1 bridged",
        "--type headless",
        "/SC ONSTART",
        "Get-NetNeighbor",
        "Refresh-SessionPath",
        "powercfg /change monitor-timeout-ac 0",
        "ScreenSaverIsSecure",
        "-NativeOnly",
        "-UninstallVm",
        "emptydrive",
        "Remove-Item $SeedIso",
        "LAN probe",
    ]
    for tok in required_tokens:
        assert tok in ps, f"Missing expected PowerShell token: {tok}"
    # Verify balanced braces & parentheses in install-windows.ps1
    assert ps.count("{") == ps.count("}"), "Unbalanced curly braces in install-windows.ps1"
    assert ps.count("(") == ps.count(")"), "Unbalanced parentheses in install-windows.ps1"
    assert load_policy()["windows_vm"]["boot_timeout_sec"] >= 360

    wiz_html = Path("/home/rsakti/bgn-nvr-suite/wizard/templates/index.html").read_text(encoding="utf-8")
    for tok in ("doc_status_mode", "doc_invoice_scheme", "doc_field_notes", "saveIdentity"):
        assert tok in wiz_html, f"Missing Step 2/5 Wizard UI token: {tok}"


def test_agent_token_extractor_full_command_and_per_uid_temp_path():
    import os
    import pytest
    from wizard.app import build_bgn_install_plan, extract_agent_token

    full_cmd = (
        "wget -nv -O install-DEMO0003.sh "
        "'https://cctv-sipgn.bgn.go.id/api/v1/install/ixXn8Q3B6fZFkffYIeNbjw_eMQuUmpkh' "
        "&& sudo bash install-DEMO0003.sh"
    )
    assert extract_agent_token(full_cmd) == "ixXn8Q3B6fZFkffYIeNbjw_eMQuUmpkh"
    assert extract_agent_token("https://cctv-sipgn.bgn.go.id/api/v1/install/tok_ABC.123") == "tok_ABC.123"
    assert extract_agent_token("raw_token_99") == "raw_token_99"
    with pytest.raises(ValueError):
        extract_agent_token("bad;rm -rf /")

    plan = build_bgn_install_plan("DEMO0003", "ka@bgn.go.id", full_cmd)
    assert plan["agent_token"] == "ixXn8Q3B6fZFkffYIeNbjw_eMQuUmpkh"
    assert f"bgn-vpn-{os.getuid()}.sh" in plan["vpn_download_cmd"]
    assert "install/ixXn8Q3B6fZFkffYIeNbjw_eMQuUmpkh" in plan["agent_cmd"]


def test_bootstrap_db_zero_demo_site_b_leak_and_config_sync(tmp_path: Path, monkeypatch):
    import json
    from wizard.app import bootstrap_kitchen_db, collect_live_kitchen_telemetry

    monkeypatch.delenv("BGN_SEED_SAMPLE", raising=False)
    fresh_db = tmp_path / "clean_kitchen.db"
    missing_cfg = tmp_path / "no_config.json"

    res_empty = bootstrap_kitchen_db(db_path=fresh_db, config_path=missing_cfg)
    assert res_empty["seeded_sample"] is False
    assert res_empty["synced_from_config"] is False
    assert list_kitchens(fresh_db) == [], "Fresh kitchen DB must NOT auto-leak Demo Site B!"

    # When cloud-init pre-seeds nvr_config.json, bootstrap syncs ONLY that kitchen + telemetry
    cfg_file = tmp_path / "nvr_config.json"
    cfg_file.write_text(
        json.dumps({
            "sppg_id": "NEWKIT99",
            "kitchen_name": "SPPG Dapur Baru 99",
            "email": "ka99@bgn.go.id",
            "ka_sppg": "Siti Aminah",
            "owner_name": "Yayasan Baru",
            "record_dir": str(tmp_path),
            "cameras": [],
        }),
        encoding="utf-8",
    )
    res_sync = bootstrap_kitchen_db(db_path=fresh_db, config_path=cfg_file)
    assert res_sync["synced_from_config"] is True
    rows = list_kitchens(fresh_db)
    assert len(rows) == 1 and rows[0]["sppg_id"] == "NEWKIT99"
    full = get_kitchen_full("NEWKIT99", db_path=fresh_db)
    assert full is not None
    assert full["os_name"] and full["ram_total_gb"] > 0 and full["root_total_gb"] > 0

    tel = collect_live_kitchen_telemetry(record_dir=str(tmp_path))
    assert tel.get("hostname") and tel.get("cpu_info") and tel.get("tier1_total_gb", 0) > 0

    # Explicit opt-in BGN_SEED_SAMPLE=1 still works
    monkeypatch.setenv("BGN_SEED_SAMPLE", "1")
    sample_db = tmp_path / "sample.db"
    res_sample = bootstrap_kitchen_db(db_path=sample_db, config_path=missing_cfg)
    assert res_sample["seeded_sample"] is True
    assert get_kitchen_full("DEMO0002", db_path=sample_db) is not None


def test_vm_provisioner_accepts_full_agent_command_and_prefer_binary():
    from wizard.vm_provisioner import build_firstboot_script, validate_vm_inputs

    full_cmd = (
        "wget -nv -O install-NEWKIT99.sh "
        "'https://cctv-sipgn.bgn.go.id/api/v1/install/tok_WinVM_98765' "
        "&& sudo bash install-NEWKIT99.sh"
    )
    v = validate_vm_inputs("NEWKIT99", "ka@bgn.go.id", full_cmd)
    assert v["agent_token"] == "tok_WinVM_98765"

    script = build_firstboot_script(
        sppg_id=v["sppg_id"],
        kitchen_name="SPPG Baru",
        email=v["email"],
        agent_token=v["agent_token"],
        vm_user=v["vm_user"],
    )
    assert "--prefer-binary" in script
    assert "tok_WinVM_98765" in script


def test_apply_camera_priorities_preserves_sub_record_no_and_trusted_kiosk_ips(tmp_path: Path):
    import importlib.util

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_p1", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    yml = tmp_path / "mediamtx.yml"
    yml.write_text(
        "paths:\n"
        "  cam_01:\n"
        "    runOnInit: ffmpeg -i rtsp://192.168.1.101:554/live/ch00_0\n"
        "    runOnInitRestart: yes\n"
        "  cam_01_sub:\n"
        "    record: no\n"
        "    runOnDemand: ffmpeg -i rtsp://192.168.1.101:554/live/ch00_0 -vf scale=640:-2\n"
        "    runOnDemandRestart: yes\n"
        "    runOnDemandCloseAfter: 15s\n"
        "  cam_02:\n"
        "    runOnDemand: ffmpeg -i rtsp://192.168.1.102:554/live/ch00_0\n"
        "    runOnDemandRestart: yes\n"
        "    runOnDemandCloseAfter: 15s\n"
        "  cam_02_sub:\n"
        "    record: no\n"
        "    runOnDemand: ffmpeg -i rtsp://192.168.1.102:554/live/ch00_1\n"
        "    runOnDemandRestart: yes\n"
        "    runOnDemandCloseAfter: 15s\n"
        "  all_others:\n",
        encoding="utf-8",
    )
    mod.MEDIAMTX_YML = yml
    mod.mtx_request = lambda method, path, payload=None: (
        200,
        {
            "items": [
                {"name": "cam_01", "runOnInit": "ffmpeg -i rtsp://192.168.1.101:554/live/ch00_0"},
                {"name": "cam_01_sub", "runOnDemand": "ffmpeg -i rtsp://192.168.1.101:554/live/ch00_0 -vf scale=640:-2"},
                {"name": "cam_02", "runOnDemand": "ffmpeg -i rtsp://192.168.1.102:554/live/ch00_0"},
                {"name": "cam_02_sub", "runOnDemand": "ffmpeg -i rtsp://192.168.1.102:554/live/ch00_1"},
                {"name": "all_others"},
            ]
        },
    )

    ok, _, saved = mod.apply_camera_priorities(["cam_02", "cam_01_sub"])
    assert ok is True
    assert saved == ["cam_02"], "Sub-stream paths must never be accepted into priority list"
    updated = yml.read_text(encoding="utf-8")
    assert "  cam_01_sub:\n    record: no\n    runOnDemand:" in updated
    assert "scale=640:-2" in updated
    assert "  cam_02_sub:\n    record: no\n    runOnDemand:" in updated
    assert "  cam_02:\n    record: yes\n    runOnInit:" in updated
    assert "  cam_01:\n    record: yes\n    runOnDemand:" in updated

    # Trusted Kiosk IP validation & proxy rejection
    assert mod.sanitize_trusted_ips("192.168.1.25, invalid, 0.0.0.0/0, ::ffff:192.168.1.30, 192.168.1.25") == [
        "192.168.1.25",
        "192.168.1.30",
    ]
    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.save_settings({"kiosk_autologin_localhost": True, "kiosk_trusted_ips": ["192.168.1.25"]})

    class _DummyHandler(mod.NVRHandler):
        def __init__(self, ip: str, headers: dict[str, str]):
            self.client_address = (ip, 50000)
            self.headers = headers

    assert _DummyHandler("192.168.1.25", {}).is_localhost_kiosk_client() is True
    assert _DummyHandler("192.168.1.25", {"X-Forwarded-For": "8.8.8.8"}).is_localhost_kiosk_client() is False
    assert _DummyHandler("192.168.1.25", {"CF-Connecting-IP": "1.1.1.1"}).is_localhost_kiosk_client() is False
    assert _DummyHandler("192.168.1.99", {}).is_localhost_kiosk_client() is False


def test_api_apply_config_preserves_overflow_dirs(tmp_path: Path, monkeypatch):
    import json
    import wizard.app as wapp

    cfg_path = tmp_path / "nvr_config.json"
    cfg_path.write_text(
        json.dumps({"sppg_id": "OVTEST01", "overflow_dirs": ["/mnt/nvr_data/rekaman_cctv"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(wapp, "BASE_DIR", tmp_path)
    monkeypatch.setattr(wapp, "_try_reload_active_mediamtx", lambda: False)
    test_db = tmp_path / "ov.db"
    init_db(test_db)
    monkeypatch.setattr(wapp, "upsert_kitchen", lambda payload, db_path=None: upsert_kitchen(payload, db_path=test_db))
    monkeypatch.setattr(wapp, "get_kitchen_full", lambda sid, db_path=None: get_kitchen_full(sid, db_path=test_db))
    monkeypatch.setattr(wapp, "export_inventory_index", lambda: {})

    client = TestClient(wapp.app)
    r = client.post(
        "/api/apply-config",
        data={
            "sppg_id": "OVTEST01",
            "kitchen_name": "SPPG Overflow Test",
            "email": "ov@bgn.go.id",
            "ka_sppg": "Test Ka",
            "owner_name": "Test Owner",
            "record_dir": str(tmp_path / "rekaman"),
            "cameras_json": json.dumps([
                {"name": "cam_01", "ip": "192.168.1.101", "main_url": "rtsp://192.168.1.101:554/live/ch00_0"}
            ]),
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["overflow_dirs_preserved"] == 1
    saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved_cfg["overflow_dirs"] == ["/mnt/nvr_data/rekaman_cctv"]


def test_indonesia_professional_pricing_engine_discounts_and_1page_invoice_pdf(tmp_path: Path):
    from wizard.pricing_engine import calculate_invoice_pricing

    # 12 cameras in Kalimantan Utara (INKINDO 2026 index 1.014 -> 4,000,000 * 1.014 = 4,056,000 -> rounded 4,050,000)
    pro_kaltara = calculate_invoice_pricing(
        mode="indonesia_pro",
        camera_count=12,
        region_code="KALTARA",
        discount_type="idr",
        discount_value=2_050_000,
        discount_label="Diskon Kemitraan SPPG",
        show_benchmark_note=True,
    )
    assert pro_kaltara["subtotal_idr"] == 4_050_000
    assert pro_kaltara["discount_idr"] == 2_050_000
    assert pro_kaltara["payable_total_idr"] == 2_000_000
    assert pro_kaltara["discount_label"] == "Diskon Kemitraan SPPG"
    assert "INKINDO 2026" in pro_kaltara["benchmark_note"]
    assert len(pro_kaltara["citations"]) >= 3

    # Percentage discount + guardrail against >100% / >subtotal (never negative!)
    pro_pct = calculate_invoice_pricing(
        mode="indonesia_pro",
        camera_count=8,
        region_code="DKI",
        discount_type="percent",
        discount_value=25,
    )
    assert pro_pct["subtotal_idr"] == 3_400_000
    assert pro_pct["discount_idr"] == 850_000
    assert pro_pct["payable_total_idr"] == 2_550_000
    assert "25%" in pro_pct["discount_label"]

    over_disc = calculate_invoice_pricing(
        mode="manual",
        manual_subtotal_idr=1_500_000,
        discount_type="idr",
        discount_value=9_999_999,
    )
    assert over_disc["discount_idr"] == 1_500_000
    assert over_disc["payable_total_idr"] == 0

    # Termin 1 (75%) on discounted manual price
    term = calculate_invoice_pricing(
        mode="manual",
        manual_subtotal_idr=2_500_000,
        discount_type="idr",
        discount_value=500_000,
        termin1=True,
    )
    assert term["net_total_idr"] == 2_000_000
    assert term["payable_total_idr"] == 1_500_000
    assert term["termin2_idr"] == 500_000

    # HTTP API /api/pricing/calculate
    client = TestClient(app)
    r_api = client.get(
        "/api/pricing/calculate",
        params={
            "mode": "indonesia_pro",
            "camera_count": 12,
            "region_code": "KALTARA",
            "discount_type": "percent",
            "discount_value": 50,
            "show_benchmark_note": "true",
        },
    )
    assert r_api.status_code == 200
    d_api = r_api.json()
    assert d_api["ok"] is True
    assert d_api["subtotal_idr"] == 4_050_000
    assert d_api["discount_idr"] == 2_025_000
    assert d_api["payable_total_idr"] == 2_025_000

    # End-to-end 1-page A4 Invoice PDF with INKINDO citation + custom discount label
    db_file = tmp_path / "pricing_inv.db"
    reports_dir = tmp_path / "reports"
    init_db(db_file)
    seed = build_demo_site_b_seed()
    seed["sppg_id"] = "PRCTST01"
    seed["kitchen_name"] = "SPPG Uji Standar Profesional"
    seed["invoice_subtotal_idr"] = pro_kaltara["payable_subtotal_idr"]
    seed["invoice_discount_idr"] = pro_kaltara["payable_discount_idr"]
    seed["invoice_discount_label"] = pro_kaltara["discount_label"]
    seed["invoice_total_idr"] = pro_kaltara["payable_total_idr"]
    seed["invoice_benchmark_note"] = pro_kaltara["benchmark_note"]
    upsert_kitchen(seed, db_path=db_file)

    docs = generate_kitchen_documents("PRCTST01", reports_dir=reports_dir, db_path=db_file)
    assert docs["invoice"]["pdf_ok"] is True
    assert docs["invoice"]["pages"] == 1, f"Discounted + cited invoice overflowed to {docs['invoice']['pages']} pages!"
    inv_html = Path(docs["invoice"]["html"]).read_text(encoding="utf-8")
    assert "Diskon Kemitraan SPPG" in inv_html
    assert "Rp 4.050.000" in inv_html
    assert "- Rp 2.050.000" in inv_html
    assert "INKINDO 2026" in inv_html


def test_dedicated_nvr_lshape_wall_engine_and_policy():
    import importlib.util

    pol = load_policy()
    kiosk_pol = pol["kiosk"]
    assert kiosk_pol["default_wall_layout"] == "focus-auto"
    assert 70 <= kiosk_pol["focus_hero_width_pct"] <= 90
    assert 70 <= kiosk_pol["focus_hero_height_pct"] <= 90
    hero_area_pct = (kiosk_pol["focus_hero_width_pct"] * kiosk_pol["focus_hero_height_pct"]) / 100.0
    assert 65.0 <= hero_area_pct <= 82.0, f"Hero area {hero_area_pct:.1f}% outside 65-82% target"

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_p3", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    kp = mod.get_kiosk_policy()
    assert kp["default_wall_layout"] == "focus-auto"
    assert kp["focus_hero_width_pct"] == kiosk_pol["focus_hero_width_pct"]
    assert kp["focus_hero_height_pct"] == kiosk_pol["focus_hero_height_pct"]
    assert kp["video_fit_default"] in ("cover", "contain")

    html = Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html").read_text(encoding="utf-8")
    required = [
        "wall-viewport-fit",
        "layout-focus",
        "focus-top-zone",
        "focus-right-strip",
        "focus-bottom-strip",
        "focus-auto",
        "focus-1+5",
        "focus-1+7",
        "focus-1+9",
        "focus-1+11",
        "auto-fit",
        "grid-4x3",
        "promoteHeroCamera",
        "toggleAutoTour",
        "toggleVideoFit",
        "openCtxMenu",
        "nvr-ctx-menu",
        "computeAutoGridDims",
    ]
    for tok in required:
        assert tok in html, f"Missing Dedicated-NVR Wall Engine token: {tok}"


def test_nego_invoice_tag_and_partnership_note_stays_1_page(tmp_path: Path):
    from wizard.doc_engine import render_html_to_pdf, render_invoice_html

    seed = build_demo_site_b_seed()
    seed["camera_count"] = 12
    seed["invoice_no"] = "INV/2026/12/003-NEGO"
    seed["invoice_tag"] = "DOKUMEN NEGO · KEMITRAAN 8 DAPUR"
    seed["invoice_subtitle"] = "Tagihan Jasa Konsultasi, Asistensi & Integrasi Sistem CCTV ke Server SIPGN BGN"
    seed["invoice_subtotal_idr"] = 4_050_000
    seed["invoice_discount_idr"] = 2_550_000
    seed["invoice_discount_label"] = "Diskon Kemitraan 8 Dapur (63%)"
    seed["invoice_total_idr"] = 1_500_000
    seed["invoice_nego_note"] = "Tarif khusus kemitraan paket 8 dapur SPPG (realisasi 3/8 dapur)."
    seed["invoice_benchmark_note"] = "Acuan tarif jasa: INKINDO 2026 — Kalimantan Utara (Indeks 1,014)."

    html_str = render_invoice_html(seed)
    assert "DOKUMEN NEGO · KEMITRAAN 8 DAPUR" in html_str
    assert "Satu Juta Lima Ratus Ribu Rupiah" in html_str
    assert "Tarif khusus kemitraan paket 8 dapur" in html_str

    h_p = tmp_path / "nego_inv.html"
    p_p = tmp_path / "nego_inv.pdf"
    h_p.write_text(html_str, encoding="utf-8")
    ok, pages, _ = render_html_to_pdf(h_p, p_p)
    assert ok and pages == 1


def test_slice_s1_scrypt_migration_tmpfs_smart_native_rtsp_and_direct_whep(tmp_path: Path):
    import hashlib
    import importlib.util
    import platform

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_s1", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. OWASP scrypt hashing (salted, unique per call) + backward-compatible auto-migration from legacy SHA-256
    h1 = mod.hash_password("SuperSecret123")
    h2 = mod.hash_password("SuperSecret123")
    assert h1.startswith("scrypt$") and h2.startswith("scrypt$")
    assert h1 != h2, "Salted scrypt hashes must be unique per invocation"

    mod.SETTINGS_FILE = tmp_path / "settings_s1.json"
    mod.save_settings({"password_hash": h1})
    assert mod.verify_password("SuperSecret123") is True
    assert mod.verify_password("WrongPass") is False

    # Legacy unsalted SHA-256 must still verify AND transparently upgrade to scrypt$
    legacy = hashlib.sha256(b"OldKitchenPass").hexdigest()
    mod.save_settings({"password_hash": legacy})
    assert mod.verify_password("OldKitchenPass") is True
    upgraded = mod.load_settings()["password_hash"]
    assert upgraded.startswith("scrypt$"), "Legacy SHA-256 must auto-migrate to scrypt on login"
    assert mod.verify_password("OldKitchenPass") is True

    # 2. RAM tmpfs snapshot directory on Linux
    if platform.system() == "Linux" and Path("/dev/shm").is_dir():
        assert str(mod._resolve_snap_dir()).startswith("/dev/shm")

    # 3. Smart Native MediaMTX RTSP for standard brands vs FFmpeg relay for V380
    cams = [
        {"name": "cam_01", "brand": "Hikvision", "main_url": "rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/101", "sub_url": "rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/102", "priority": True},
        {"name": "cam_02", "brand": "Dahua", "main_url": "rtsp://admin:pass@192.168.1.51:554/cam/realmonitor?channel=1&subtype=0", "sub_url": None, "priority": False},
        {"name": "cam_03", "brand": "V380 Pro", "main_url": "rtsp://192.168.1.133:554/live/ch00_0", "sub_url": "rtsp://192.168.1.133:554/live/ch00_1", "priority": True},
    ]
    yml = generate_mediamtx_yml(cams, "/mnt/data/rekaman_cctv")
    assert "  cam_01:\n    source: rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/102\n    rtspTransport: tcp\n    sourceOnDemand: no\n    record: yes" in yml
    assert "  cam_01_sub:\n    record: no\n    source: rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/102\n    rtspTransport: tcp\n    sourceOnDemand: yes" in yml
    assert "  cam_02:\n    source: rtsp://admin:pass@192.168.1.51:554/cam/realmonitor?channel=1&subtype=0\n    rtspTransport: tcp\n    sourceOnDemand: yes" in yml
    assert "  cam_03:\n    runOnInit: ffmpeg" in yml and "-allowed_media_types video" in yml

    # 4. pair_dual_stream_paths supports native RTSP priority flag accurately
    paired = mod.pair_dual_stream_paths(
        [
            {"name": "cam_01", "source": "rtsp://192.168.1.50:554/ch1", "sourceOnDemand": False},
            {"name": "cam_02", "source": "rtsp://192.168.1.51:554/ch1", "sourceOnDemand": True},
        ],
        {"cam_01": {"ready": True}},
    )
    assert paired[0]["priority"] is True and paired[0]["native_rtsp"] is True
    assert paired[1]["priority"] is False and paired[1]["native_rtsp"] is True

    # 5. Direct WHEP <video> player & 1-click capture wired in nvr-web/index.html
    html = Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html").read_text(encoding="utf-8")
    for tok in ("mountDirectWhepVideo", "cleanupWhepSession", "cleanupGridWhepSessions", "captureVideoFrame", "/whep/", "live-video-el"):
        assert tok in html, f"Missing Direct WHEP frontend token: {tok}"


def test_slice_s2_ai_readiness_audit_and_10_bgn_zones():
    from wizard.ai_readiness import (
        analyze_grayscale_frame,
        evaluate_camera_metrics,
        get_ai_readiness_policy,
    )

    pol = get_ai_readiness_policy()
    assert len(pol["bgn_zones"]) == 10
    zone_codes = {z["code"] for z in pol["bgn_zones"]}
    assert {"loading", "persiapan", "masak", "packing", "cuci_ompreng", "distribusi"}.issubset(zone_codes)

    # Sharp high-contrast 160x90 frame vs dark flat blurred frame
    sharp_bytes = bytes((200 if (x + y) % 2 == 0 else 60) for y in range(90) for x in range(160))
    sharp_stats = analyze_grayscale_frame(sharp_bytes, 160, 90)
    assert sharp_stats["frame_ok"] == 1.0
    assert 100 <= sharp_stats["mean_luma"] <= 160
    assert sharp_stats["sharpness_score"] > 50.0

    dark_blur = bytes([18] * (160 * 90))
    dark_stats = analyze_grayscale_frame(dark_blur, 160, 90)
    assert dark_stats["mean_luma"] == 18.0
    assert dark_stats["sharpness_score"] == 0.0

    # Good HD camera -> READY (100)
    ok_res = evaluate_camera_metrics(1920, 1080, 15.0, "h264", 650, sharp_stats, pol, url="rtsp://192.168.1.50/ch00_0")
    assert ok_res["status"] == "READY" and ok_res["score"] == 100

    # Sub-stream 640x360 -> FAIL with explicit ch00_1 hint
    sub_res = evaluate_camera_metrics(640, 360, 15.0, "h264", 500, sharp_stats, pol, url="rtsp://192.168.1.50/live/ch00_1")
    assert sub_res["status"] == "FAIL"
    assert any("ch00_1" in msg for msg in sub_res["issues"])

    # Dark & blurry 720p lens -> FAIL/WARN with both brightness & blur guidance
    blur_res = evaluate_camera_metrics(1280, 720, 12.0, "h264", 900, dark_stats, pol)
    assert blur_res["status"] in ("WARN", "FAIL")
    joined_w = " ".join(blur_res["warnings"]).lower()
    assert "gelap" in joined_w and "buram" in joined_w

    # HTTP API /api/ai/zones & /api/ai/audit-cameras
    client = TestClient(app)
    rz = client.get("/api/ai/zones")
    assert rz.status_code == 200 and len(rz.json()["bgn_zones"]) == 10
    ra = client.post("/api/ai/audit-cameras", json={"cameras": []})
    assert ra.status_code == 200 and ra.json()["ok"] is True and ra.json()["bgn_zones_total"] == 10


def test_slice_s3_opt_in_ai_hooks_auth_schedule_and_event_ringbuffer(tmp_path: Path):
    import importlib.util
    import json
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    pol = load_policy()
    assert pol["ai_hooks"]["enabled"] is False, "AI hooks MUST default to OFF (opt-in)"
    assert pol["ai_hooks"]["ai_snapshot_jpeg_q"] == 2
    assert pol["ai_hooks"]["max_event_log"] >= 50

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_s3", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Isolate files into tmp_path
    mod.SETTINGS_FILE = tmp_path / "settings_s3.json"
    mod.SESSIONS_FILE = tmp_path / "sessions_s3.json"
    mod.AI_EVENTS_FILE = tmp_path / "ai_events_s3.json"
    mod.SNAP_DIR = tmp_path / "snaps_s3"
    mod.SNAP_DIR.mkdir(parents=True, exist_ok=True)
    cfg_file = tmp_path / "nvr_config_s3.json"
    cfg_file.write_text(json.dumps({
        "sppg_id": "TSTAI001",
        "kitchen_name": "SPPG Uji AI",
        "cameras": [
            {"name": "cam_01", "main_url": "rtsp://127.0.0.1:1/unused", "ai_zone": "masak", "priority": True},
        ],
    }), encoding="utf-8")
    mod.CONFIG_FILE = cfg_file

    # 1. Schedule checker (daytime & overnight)
    assert mod.is_within_schedule("04:00", "04:00", "13:00") is True
    assert mod.is_within_schedule("09:15", "04:00", "13:00") is True
    assert mod.is_within_schedule("13:00", "04:00", "13:00") is True
    assert mod.is_within_schedule("03:59", "04:00", "13:00") is False
    assert mod.is_within_schedule("13:01", "04:00", "13:00") is False
    assert mod.is_within_schedule("23:30", "22:00", "05:00") is True
    assert mod.is_within_schedule("02:15", "22:00", "05:00") is True
    assert mod.is_within_schedule("12:00", "22:00", "05:00") is False

    # 2. Webhook URL validation guardrail
    try:
        mod._validate_webhook_url("file:///etc/passwd")
        assert False, "file:// URL must be rejected"
    except ValueError:
        pass
    assert mod._validate_webhook_url("https://n8n.example.id/hook") == "https://n8n.example.id/hook"

    # 3. Zero-overhead fast path when OFF
    assert mod.load_settings()["ai_hooks_enabled"] is False
    assert mod.maybe_dispatch_periodic_ai_hook(now_hhmm="08:00") is None

    # Prepare a valid dummy JPEG (>500 bytes) in SNAP_DIR to verify HD snapshot header serving
    (mod.SNAP_DIR / "cam_01_ai_hd.jpg").write_bytes(b"\xff\xd8\xff\xe0" + (b"\x11" * 700) + b"\xff\xd9")

    # Capture Telegram alerts without external network calls
    tg_sent: list[str] = []
    mod.send_telegram = lambda text, token=None, chat_id=None: (tg_sent.append(text) or True, "ok")

    # Start ephemeral local HTTP server on random free port
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.NVRHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        remote_hdr = {"X-Forwarded-For": "203.0.113.10"}

        def _req(path: str, method: str = "GET", headers: dict | None = None, payload: dict | None = None):
            hdrs = dict(remote_hdr)
            if headers:
                hdrs.update(headers)
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, dict(resp.headers.items()), resp.read()
            except urllib.error.HTTPError as e:
                return e.code, dict(e.headers.items()), e.read()

        # 4. Save key while ai_hooks_enabled is STILL OFF -> remote call MUST be rejected (401)
        mod.save_settings({"ai_hooks_enabled": False, "ai_api_key": "bgnai_secret_key_99"})
        st, _, _ = _req("/api/ai/cameras", headers={"X-AI-Key": "bgnai_secret_key_99"})
        assert st == 401, f"Disabled AI hooks must reject even valid X-AI-Key (got {st})"

        # 5. Enable AI hooks -> missing/wrong key returns 401; valid key returns 200
        mod.save_settings({
            "ai_hooks_enabled": True,
            "ai_api_key": "bgnai_secret_key_99",
            "ai_telegram_alerts": True,
            "telegram_bot_token": "dummy-token",
            "telegram_chat_id": "123456",
        })
        st_no, _, _ = _req("/api/ai/cameras")
        st_bad, _, _ = _req("/api/ai/cameras", headers={"X-AI-Key": "wrong_key"})
        st_ok, _, body_ok = _req("/api/ai/cameras", headers={"X-AI-Key": "bgnai_secret_key_99"})
        assert st_no == 401 and st_bad == 401 and st_ok == 200
        cams_json = json.loads(body_ok.decode("utf-8"))
        assert cams_json["ok"] is True and cams_json["sppg_id"] == "TSTAI001"
        assert cams_json["cameras"][0]["ai_zone"] == "masak"
        assert "hairnet" in cams_json["cameras"][0]["required_ppe"]

        # /api/me exposes boolean flag but NEVER leaks ai_api_key
        st_me, _, body_me = _req("/api/me")
        me_json = json.loads(body_me.decode("utf-8"))
        assert st_me == 200 and me_json["ai_hooks_enabled"] is True
        assert "ai_api_key" not in me_json

        # 6. HD Snapshot endpoint headers & JPEG bytes
        st_snap, hdr_snap, raw_snap = _req("/api/ai/snapshot/cam_01", headers={"X-AI-Key": "bgnai_secret_key_99"})
        assert st_snap == 200 and raw_snap.startswith(b"\xff\xd8")
        assert hdr_snap.get("X-AI-Zone") == "masak"
        assert "hairnet" in (hdr_snap.get("X-AI-Required-PPE") or "")
        assert hdr_snap.get("X-SPPG-ID") == "TSTAI001"

        # 7. POST /api/ai/events violation -> persists + triggers Early Warning Telegram
        st_ev, _, body_ev = _req(
            "/api/ai/events",
            method="POST",
            headers={"X-AI-Key": "bgnai_secret_key_99"},
            payload={
                "camera": "cam_01",
                "status": "violation",
                "summary": "Petugas area masak tidak memakai hairnet",
                "missing_ppe": ["hairnet"],
                "confidence": 0.91,
            },
        )
        assert st_ev == 201
        ev_res = json.loads(body_ev.decode("utf-8"))["event"]
        assert ev_res["telegram_notified"] is True
        assert len(tg_sent) == 1 and "EARLY WARNING AI SOP" in tg_sent[0]

        st_list, _, body_list = _req("/api/ai/events?limit=10", headers={"X-AI-Key": "bgnai_secret_key_99"})
        assert st_list == 200
        items = json.loads(body_list.decode("utf-8"))["items"]
        assert len(items) == 1 and items[0]["camera"] == "cam_01"

        # 8. Ring-buffer cap enforcement
        orig_pol = mod.get_ai_hooks_policy
        mod.get_ai_hooks_policy = lambda: {**orig_pol(), "max_event_log": 25}
        for i in range(30):
            mod.record_ai_event({"camera": "cam_01", "status": "ok", "summary": f"cek-{i}"}, send_alerts=False)
        capped = mod.load_ai_events()
        assert len(capped) == 25 and capped[0]["summary"] == "cek-29"
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 9. Collapsed-by-default opt-in UI panel present in nvr-web/index.html
    html = Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html").read_text(encoding="utf-8")
    assert '<details id="ai-addon-panel"' in html
    assert '<details id="ai-addon-panel" open' not in html
    for tok in ("saveAiSettings", "testAiWebhook", "generateAiApiKey", "loadAiEvents", "/api/ai/events"):
        assert tok in html, f"Missing opt-in AI UI token: {tok}"


def test_slice_r1_windows_autostart_system_vbox_home_and_resilience_policy():
    pol = load_policy()
    nr = pol["network_resilience"]
    assert 10 <= nr["vm_autostart_delay_sec"] <= 120
    assert 2 <= nr["vm_autostart_retries"] <= 10
    assert 10 <= nr["vm_autostart_retry_delay_sec"] <= 120
    assert nr["reconcile_enabled"] is True
    assert 15 <= nr["reconcile_offline_sec"] <= 300
    assert nr["reconcile_cooldown_sec"] >= 60

    ps = Path("/home/rsakti/bgn-nvr-suite/install-windows.ps1").read_text(encoding="utf-8")
    required = [
        "Register-VmAutoStartTask",
        "VBOX_USER_HOME",
        "NT AUTHORITY\\SYSTEM",
        "LogonType ServiceAccount",
        "Register-ScheduledTask",
        "-AtStartup",
        "-AtLogOn",
        "ExecutionTimeLimit ([TimeSpan]::Zero)",
        "-StartWhenAvailable",
        "-AllowStartIfOnBatteries",
        "start-bgn-vm.cmd",
        "detach-missing-iso.ps1",
        "status-bgn-vm.cmd",
        "autostart.log",
        '/RU "SYSTEM"',
        "MDNS=$MdnsHost",
    ]
    for tok in required:
        assert tok in ps, f"Missing Slice R1 Windows power-outage resilience token: {tok}"
    # Ensure vulnerable legacy unprivileged schtasks line is completely gone
    assert '/SC ONSTART /RL HIGHEST /TR "`"$VBoxExe`"' not in ps
    # Braces & parens remain strictly balanced
    assert ps.count("{") == ps.count("}"), "Unbalanced curly braces in install-windows.ps1"
    assert ps.count("(") == ps.count(")"), "Unbalanced parentheses in install-windows.ps1"


def test_slice_r2_self_healing_mac_ip_cyclic_swap_and_optional_router_dhcp(tmp_path: Path):
    import importlib.util
    import json
    from wizard.network_resilience import (
        apply_mikrotik_dhcp_reservations,
        build_dhcp_reservation_entries,
        format_dhcp_reservation_csv,
        identify_router_vendor,
        normalize_mac,
    )

    # 1. MAC normalizer rejects broadcast/zero/multicast while accepting valid unicast (including 02:42:47 VM MAC)
    assert normalize_mac("5C-4E-EE-C3-7E-89") == "5c:4e:ee:c3:7e:89"
    assert normalize_mac("02:42:47:ab:cd:ef") == "02:42:47:ab:cd:ef"
    assert normalize_mac("ff:ff:ff:ff:ff:ff") == ""
    assert normalize_mac("01:00:5e:00:00:01") == ""

    # 2. Router vendor identification (MikroTik auto-API vs TP-Link / Huawei / ZTE non-API)
    mt = identify_router_vendor("d4:01:c3:11:22:33", "RouterOS router configuration page")
    assert mt["supports_auto_api"] is True and mt["api_type"] == "mikrotik_rest"
    hw = identify_router_vendor("88:65:9f:f3:a8:50", "Huawei HG8245H")
    assert hw["supports_auto_api"] is False and hw["api_type"] == "none"
    tp = identify_router_vendor("50:c7:bf:aa:bb:cc", "TL-WR845N")
    assert tp["supports_auto_api"] is False

    # 3. MikroTik REST API payload verification (convert dynamic -> static + create new static; zero password leak)
    mt_calls: list[tuple[str, str, dict | None]] = []

    def fake_mt_opener(req, timeout):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        mt_calls.append((req.get_method(), req.full_url, body))
        if req.get_method() == "GET":
            return 200, json.dumps([
                {".id": "*A1", "mac-address": "5C:4E:EE:C3:7E:89", "address": "192.168.1.12", "dynamic": "true"},
            ]).encode("utf-8")
        return 200, b"{}"

    entries = build_dhcp_reservation_entries(
        [
            {"name": "cam_01", "display_name": "Dapur 1", "mac": "5c:4e:ee:c3:7e:89", "ip": "192.168.1.10"},
            {"name": "cam_02", "display_name": "Dapur 2", "mac": "38:54:f5:9c:a0:7d", "ip": "192.168.1.11"},
        ],
        local_ip="192.168.1.52",
        local_mac="02:42:47:11:22:33",
        sppg_id="DEMO0003",
    )
    assert len(entries) == 3
    csv_txt = format_dhcp_reservation_csv(entries)
    assert "5c:4e:ee:c3:7e:89" in csv_txt and "BGN-NVR-DEMO0003" in csv_txt

    mt_res = apply_mikrotik_dhcp_reservations(
        "192.168.1.1", "admin", "SuperSecretRouterPwd", entries[:2], http_opener=fake_mt_opener
    )
    assert mt_res["ok"] is True and mt_res["applied_count"] == 2
    assert "SuperSecretRouterPwd" not in json.dumps(mt_res)
    methods_urls = [(m, u) for m, u, _ in mt_calls]
    assert any(m == "POST" and u.endswith("/make-static") for m, u in methods_urls)
    assert any(m == "PATCH" and "*A1" in u for m, u in methods_urls)
    assert any(m == "PUT" and u.endswith("/rest/ip/dhcp-server/lease") for m, u in methods_urls)

    # 4. Exact SPPG Demo Site C Cyclic 4-Camera DHCP Swap + Native RTSP Self-Healing Reconciler
    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_r2", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # IP boundary safety check (.1 must never corrupt .10 or .12)
    assert mod._replace_ip_in_rtsp_text("rtsp://192.168.1.10/ch0 rtsp://192.168.1.1/ch0", "192.168.1.1", "192.168.1.99") == "rtsp://192.168.1.10/ch0 rtsp://192.168.1.99/ch0"

    cams_before = [
        {"name": "cam_01", "display_name": "Dapur 1", "brand": "V380", "ip": "192.168.1.10", "mac": "5c:4e:ee:c3:7e:89", "main_url": "rtsp://admin@192.168.1.10/live/ch00_0", "sub_url": "rtsp://admin@192.168.1.10/live/ch00_1", "priority": True},
        {"name": "cam_02", "display_name": "Dapur 2", "brand": "V380", "ip": "192.168.1.11", "mac": "38:54:f5:9c:a0:7d", "main_url": "rtsp://admin@192.168.1.11/live/ch00_0", "sub_url": "rtsp://admin@192.168.1.11/live/ch00_1", "priority": True},
        {"name": "cam_03", "display_name": "Dapur 3", "brand": "V380", "ip": "192.168.1.12", "mac": "38:54:f5:17:79:8b", "main_url": "rtsp://admin@192.168.1.12/live/ch00_0", "sub_url": "rtsp://admin@192.168.1.12/live/ch00_1", "priority": True},
        {"name": "cam_04", "display_name": "Dapur 4", "brand": "V380", "ip": "192.168.1.47", "mac": "38:54:f5:04:9c:2b", "main_url": "rtsp://admin@192.168.1.47/live/ch00_0", "sub_url": "rtsp://admin@192.168.1.47/live/ch00_1", "priority": True},
        {"name": "cam_05", "display_name": "Gudang", "brand": "Hikvision", "ip": "192.168.1.20", "mac": "bc:ad:28:11:22:33", "main_url": "rtsp://admin:pass@192.168.1.20:554/Streaming/Channels/101", "sub_url": "rtsp://admin:pass@192.168.1.20:554/Streaming/Channels/102", "priority": True},
    ]
    cfg_file = tmp_path / "nvr_config_r2.json"
    cfg_file.write_text(json.dumps({"sppg_id": "DEMO0003", "kitchen_name": "SPPG Demo Site C", "cameras": cams_before}), encoding="utf-8")
    yml_file = tmp_path / "mediamtx_r2.yml"
    yml_file.write_text(generate_mediamtx_yml(cams_before, "/mnt/data/rekaman_cctv"), encoding="utf-8")

    mod.CONFIG_FILE = cfg_file
    mod.MEDIAMTX_YML = yml_file
    mod.SETTINGS_FILE = tmp_path / "settings_r2.json"
    mod.RECONCILE_LOG_FILE = tmp_path / "reconcile_r2.json"
    mod._RECONCILE_LAST_BY_CAM.clear()
    mod.save_settings({"telegram_enabled": True, "telegram_bot_token": "tok", "telegram_chat_id": "123", "reconcile_enabled": True})

    tg_msgs: list[str] = []
    mod.send_telegram = lambda text, token=None, chat_id=None: (tg_msgs.append(text) or True, "ok")

    # Simulate exact Demo Site C cyclic DHCP shuffle after dawn power outage
    new_arp = {
        "5c:4e:ee:c3:7e:89": "192.168.1.12",  # cam_01 took cam_03's old .12!
        "38:54:f5:9c:a0:7d": "192.168.1.9",   # cam_02 moved .11 -> .9
        "38:54:f5:17:79:8b": "192.168.1.11",  # cam_03 took cam_02's old .11!
        "38:54:f5:04:9c:2b": "192.168.1.8",   # cam_04 moved .47 -> .8
        "bc:ad:28:11:22:33": "192.168.1.25",  # cam_05 Hikvision Native RTSP moved .20 -> .25
    }
    mtx_patches: list[tuple[str, dict]] = []
    mtx_items = []
    for c in cams_before:
        if c["brand"] == "Hikvision":
            mtx_items.append({"name": c["name"], "source": c["main_url"]})
            mtx_items.append({"name": f"{c['name']}_sub", "source": c["sub_url"]})
        else:
            mtx_items.append({"name": c["name"], "runOnInit": f"ffmpeg -i {c['main_url']} -c:v copy"})
            mtx_items.append({"name": f"{c['name']}_sub", "runOnDemand": f"ffmpeg -i {c['sub_url']} -c:v copy"})

    def fake_mtx(method, path, payload=None):
        if method == "GET" and path == "/v3/config/paths/list":
            return 200, {"items": mtx_items}
        if method == "PATCH":
            mtx_patches.append((path, payload))
            return 200, {}
        return 200, {}

    # Anti-false-positive: if port_checker fails, zero cameras updated
    mod._RECONCILE_LAST_BY_CAM.clear()
    res_closed = mod.reconcile_camera_ips_by_mac(
        force=True,
        arp_reader=lambda: new_arp,
        arp_sweeper=lambda p: None,
        port_checker=lambda ip, port: False,
        mtx_requester=fake_mtx,
    )
    assert res_closed["updated_count"] == 0

    # Real recovery pass triggered by watchdog detecting cam_01 & cam_04 offline
    mod._RECONCILE_LAST_BY_CAM.clear()
    res = mod.reconcile_camera_ips_by_mac(
        force=False,
        offline_names={"cam_01", "cam_04"},
        arp_reader=lambda: new_arp,
        arp_sweeper=lambda p: None,
        port_checker=lambda ip, port: True,
        mtx_requester=fake_mtx,
        now_ts=1000.0,
    )
    assert res["ok"] is True and res["updated_count"] == 5
    saved_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in saved_cfg["cameras"]}
    assert by_name["cam_01"]["ip"] == "192.168.1.12" and "192.168.1.12/live/ch00_0" in by_name["cam_01"]["main_url"]
    assert by_name["cam_02"]["ip"] == "192.168.1.9" and "192.168.1.9/live/ch00_1" in by_name["cam_02"]["sub_url"]
    assert by_name["cam_03"]["ip"] == "192.168.1.11"
    assert by_name["cam_04"]["ip"] == "192.168.1.8"
    assert by_name["cam_05"]["ip"] == "192.168.1.25"

    yml_after = yml_file.read_text(encoding="utf-8")
    assert "192.168.1.25:554/Streaming/Channels/102" in yml_after
    assert "192.168.1.25:554/Streaming/Channels/102" in yml_after
    assert yml_after.count("record: no") == 5, "All 5 *_sub blocks must keep record: no intact!"
    assert len(mtx_patches) == 10, f"Expected 10 live MediaMTX patches (5 main + 5 sub), got {len(mtx_patches)}"
    assert len(mod.load_reconcile_events()) == 5
    assert len(tg_msgs) == 1 and "Self-Healing MAC→IP" in tg_msgs[0]

    # 5. FastAPI /api/network/dhcp-reserve (preview) + collapsed optional panel & NVR button checks
    client = TestClient(app)
    r_prev = client.post("/api/network/dhcp-reserve", json={"mode": "preview", "sppg_id": "DEMO0003", "cameras": cams_before[:2]})
    assert r_prev.status_code == 200 and r_prev.json()["ok"] is True and len(r_prev.json()["entries"]) >= 2

    wiz_html = Path("/home/rsakti/bgn-nvr-suite/wizard/templates/index.html").read_text(encoding="utf-8")
    assert '<details id="router-dhcp-panel"' in wiz_html
    assert '<details id="router-dhcp-panel" open' not in wiz_html
    assert "detectRouter" in wiz_html and "applyMikrotikDhcp" in wiz_html

    nvr_html = Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html").read_text(encoding="utf-8")
    assert "reconcileCamerasNow" in nvr_html and "/api/cameras/reconcile" in nvr_html and "127.0.0.1:8554" in nvr_html


def test_field_hotfix_firstboot_chown_1klik_installer_full_drive_and_wizard_express():
    import base64
    import re
    import subprocess
    from wizard.vm_provisioner import build_cloud_init_user_data

    # 1. bgn-firstboot.sh must re-chown SUITE_DIR AFTER root Step 5 (prevents SQLite 500 readonly DB)
    ud = build_cloud_init_user_data("DEMO0004", "SPPG Demo Site D", "operator@example.com", "tok_xyz")
    m = re.search(r"content:\s+([A-Za-z0-9+/=]+)", ud)
    assert m
    script = base64.b64decode(m.group(1)).decode("utf-8")
    r_sh = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
    assert r_sh.returncode == 0, r_sh.stderr
    idx_step5 = script.index("_execute_bgn_install_linux")
    idx_final_chown = script.rindex('chown -R "$VM_USER:$VM_USER" "$SUITE_DIR"')
    assert idx_final_chown > idx_step5, "Final chown MUST run after root Step 5 to prevent readonly SQLite DB!"
    assert "systemctl restart bgn-wizard.service" in script[idx_final_chown:]

    # 2. INSTALL-WINDOWS-1KLIK.bat auto-elevates with ExecutionPolicy Bypass & NoExit
    bat = Path("/home/rsakti/bgn-nvr-suite/INSTALL-WINDOWS-1KLIK.bat").read_text(encoding="utf-8")
    for tok in ("install-windows.ps1", "-Verb RunAs", "-ExecutionPolicy Bypass", "-NoExit"):
        assert tok in bat, f"Missing token in INSTALL-WINDOWS-1KLIK.bat: {tok}"

    # 3. install-windows.ps1 has transcript, anti-silent-close trap, corrupted OVA auto-heal & full non-OS Drive D: sizing
    pol = load_policy()["windows_vm"]
    assert pol["auto_use_full_non_os_drive"] is True
    assert pol["non_os_reserve_gb"] == 10
    assert pol["os_drive_reserve_gb"] == 25
    assert pol["max_data_disk_gb"] >= 1000

    ps = Path("/home/rsakti/bgn-nvr-suite/install-windows.ps1").read_text(encoding="utf-8")
    for tok in (
        "Start-Transcript",
        "trap {",
        "auto_use_full_non_os_drive",
        "non_os_reserve_gb",
        "os_drive_reserve_gb",
        "Cache offline OVA korup",
        "Optimalisasi Storage Drive",
    ):
        assert tok in ps, f"Missing hotfix token in install-windows.ps1: {tok}"
    assert ps.count("{") == ps.count("}"), "Unbalanced curly braces in install-windows.ps1"
    assert ps.count("(") == ps.count(")"), "Unbalanced parentheses in install-windows.ps1"

    # 4. Wizard UI includes 1-Click Auto-Setup Express flow
    wiz_html = Path("/home/rsakti/bgn-nvr-suite/wizard/templates/index.html").read_text(encoding="utf-8")
    for tok in ("runOneClickSetup", "Auto-Setup Penuh (1-Klik)", "oneClickLog", "saveIdentity(false)", "applyConfig(false)"):
        assert tok in wiz_html, f"Missing 1-click Wizard UX token: {tok}"


def test_responsive_lshape_and_multi_overflow_policy():
    """Verify responsive L-Shape kiosk policy params and multi-mount overflow discovery."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("nvr_srv_test", "/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    kp = mod.get_kiosk_policy()
    assert 1.2 <= kp["tile_target_aspect"] <= 2.4
    assert 55 <= kp["lshape_hero_min_width_pct"] < kp["lshape_hero_max_width_pct"] <= 90
    assert 55 <= kp["lshape_hero_min_height_pct"] < kp["lshape_hero_max_height_pct"] <= 90
    assert kp["lshape_min_bottom_height_px"] >= 80
    assert kp["lshape_min_right_width_px"] >= 120
    html = Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html").read_text(encoding="utf-8")
    for tok in (
        "computeResponsiveLShape",
        "applyFocusGridVars",
        "attachLShapeResizeObserver",
        "cleanupSingleWhepSession",
        "swapFocusHeroInPlace",
        "tour_skip_offline",
        "seekRecToDaySec",
        "jumpRecToTime",
        "captureRecFrame",
        "rec-jump-time",
        "100dvh",
        "focus-portrait",
        "visualViewport",
        "orientationchange",
        "resolveStreamName",
        "toggleHeroQuality",
        "toggleHeroAudio",
        "pauseStreamsWhenHidden",
    ):
        assert tok in html, f"Missing responsive L-Shape / zero-flicker token in nvr-web/index.html: {tok}"
    assert isinstance(kp["tour_skip_offline"], bool)


def test_audit_module_scoring_and_page():
    """Verify /audit page, readiness scoring, and 2-page HTML audit report."""
    from wizard.audit_engine import compute_readiness_score, render_audit_report_html
    c = TestClient(app)
    r = c.get("/audit")
    assert r.status_code == 200
    assert "Jalankan Pemindaian Otomatis" in r.text

    sc_ok = compute_readiness_score(10, 0, 0, 1)
    assert sc_ok["score"] == 100
    assert sc_ok["verdict_level"] == "ok"

    sc_low = compute_readiness_score(4, 2, 4, 0)
    assert sc_low["verdict_level"] == "danger"
    assert sc_low["shortfall_cameras"] == 4

    sample = {
        "timestamp": "18 Des 2026 04:45 WITA",
        "kitchen_name": "SPPG Uji Audit",
        "location": "Kota Tarakan",
        "network": {"ssid": "SPPG-Test", "band": "5 GHz", "subnet": "192.168.1.0/24", "gateway": "192.168.1.1"},
        "summary": {"supported_count": 10, "needs_config_count": 0, "locked_manual_count": 0, "nvr_count": 1, "total_detected": 11},
        "scoring": sc_ok,
        "devices": [{"ip": "192.168.1.10", "category": "SUPPORT_SIPGN", "brand": "Xihancam", "resolution": "h264,1280,720", "note": "OK"}],
    }
    html = render_audit_report_html(sample)
    assert "SPPG Uji Audit" in html
    assert "CCTV MBG 2.0" in html


def test_rbac_slice1_hierarchy_delegation_ceiling_and_rolling_kasppg(tmp_path: Path):
    """Verify 8 fixed SPPG roles, legacy session migration, Ka. SPPG privilege ceiling, and 0-sec rolling revocation."""
    import importlib.util
    import json
    import re
    import threading
    import time
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_rbac_s1a", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.SESSIONS_FILE = tmp_path / "sessions.json"
    mod.RECORDINGS_DIR = tmp_path / "rec"
    mod.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    mod.SESSIONS.clear()
    mod.LOGIN_ATTEMPTS.clear()

    pol = mod.get_rbac_policy()
    expected_roles = {"mitra", "teknisi", "kasppg", "ahli_gizi", "akuntan", "admin_kantor", "aslap", "security"}
    assert expected_roles.issubset(set(pol["roles"].keys()))
    assert pol["roles"]["mitra"]["tier"] == 1 and pol["roles"]["teknisi"]["tier"] == 1
    assert pol["roles"]["kasppg"]["tier"] == 2
    for sr in ("ahli_gizi", "akuntan", "admin_kantor", "aslap", "security"):
        assert pol["roles"][sr]["tier"] == 3

    # 1. Legacy scalar sessions.json `{token: float_exp}` must transparently upgrade to teknisi session
    legacy_tok = "legacy_token_demo_site_b_active"
    (tmp_path / "sessions.json").write_text(json.dumps({legacy_tok: time.time() + 7200}), encoding="utf-8")
    mod.load_sessions()
    sdata = mod.get_session_data(legacy_tok)
    assert sdata is not None and sdata["role"] == "teknisi"

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.NVRHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"

        def _api(path: str, method: str = "GET", token: str | None = None, payload: dict | None = None):
            hdrs = {"X-Forwarded-For": "198.51.100.10", "X-Requested-With": "NVR-Web"}
            if token:
                hdrs["Cookie"] = f"nvr_session={token}"
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    hmap = dict(resp.headers.items())
                    hmap["Set-Cookie"] = " | ".join(resp.headers.get_all("Set-Cookie") or [])
                    return resp.status, hmap, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = {"raw": raw}
                hmap = dict(e.headers.items())
                hmap["Set-Cookie"] = " | ".join(e.headers.get_all("Set-Cookie") or [])
                return e.code, hmap, parsed

        def _extract_session_cookie(hdrs: dict) -> str:
            sc = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
            m = re.search(r"nvr_session=([a-f0-9]+)", sc)
            return m.group(1) if m else ""

        # Anti-lockout: cannot disable the sole active Tier 1 account (`admin` -> `teknisi`)
        st_lock, _, _ = _api("/api/users/admin", method="PUT", token=legacy_tok, payload={"enabled": False})
        assert st_lock == 400

        # Create `mitra` (Owner) and `kasppg_lama` (Outgoing Kepala SPPG scoped to cam_01, cam_02)
        st_m, _, _ = _api(
            "/api/users",
            method="POST",
            token=legacy_tok,
            payload={"username": "owner_yayasan", "display_name": "Ketua Yayasan", "role": "mitra", "password": "MitraPass99"},
        )
        assert st_m == 201

        st_lm, hdr_m, d_lm = _api("/api/login", method="POST", payload={"username": "owner_yayasan", "password": "MitraPass99"})
        assert st_lm == 200 and d_lm["role"] == "mitra"
        mitra_tok = _extract_session_cookie(hdr_m)
        assert mitra_tok

        st_k, _, _ = _api(
            "/api/users",
            method="POST",
            token=mitra_tok,
            payload={
                "username": "kasppg_lama",
                "display_name": "Ka. SPPG Periode 1",
                "role": "kasppg",
                "password": "KasppgOld123",
                "allowed_cameras": ["cam_01", "cam_02"],
            },
        )
        assert st_k == 201

        st_lk, hdr_k, _ = _api("/api/login", method="POST", payload={"username": "kasppg_lama", "password": "KasppgOld123"})
        assert st_lk == 200
        kasppg_tok = _extract_session_cookie(hdr_k)

        # 2. By default `kasppg_can_manage_staff` is False -> Ka. SPPG CANNOT manage staff
        st_deny_list, _, _ = _api("/api/users", token=kasppg_tok)
        st_deny_add, _, _ = _api(
            "/api/users",
            method="POST",
            token=kasppg_tok,
            payload={"username": "gizi1", "role": "ahli_gizi", "password": "GiziPass123"},
        )
        assert st_deny_list == 403 and st_deny_add == 403

        # 3. Mitra authorizes `kasppg_can_manage_staff = True` -> Ka. SPPG can manage Tier 3 WITHIN privilege ceiling
        st_auth, _, _ = _api("/api/settings", method="POST", token=mitra_tok, payload={"kasppg_can_manage_staff": True})
        assert st_auth == 200

        # Ka. SPPG creates `ahli_gizi` within ceiling -> 201
        st_gizi_ok, _, d_gizi = _api(
            "/api/users",
            method="POST",
            token=kasppg_tok,
            payload={"username": "gizi1", "display_name": "Rina S.Gz", "role": "ahli_gizi", "password": "GiziPass123", "allowed_cameras": ["cam_01"]},
        )
        assert st_gizi_ok == 201 and d_gizi["user"]["role"] == "ahli_gizi"

        # Privilege Ceiling: Ka. SPPG tries to grant `recordings:delete` (which Ka. SPPG lacks) -> 403
        st_esc_perm, _, _ = _api(
            "/api/users/gizi1",
            method="PUT",
            token=kasppg_tok,
            payload={"permissions": ["live:view", "recordings:delete"]},
        )
        assert st_esc_perm == 403

        # Privilege Ceiling: Ka. SPPG tries to grant `cam_99` outside Ka. SPPG's own `allowed_cameras` -> 403
        st_esc_cam, _, _ = _api(
            "/api/users/gizi1",
            method="PUT",
            token=kasppg_tok,
            payload={"allowed_cameras": ["cam_99"]},
        )
        assert st_esc_cam == 403

        # Hierarchy Guard: Ka. SPPG tries to create/modify Tier 1 (`mitra`) or Tier 2 (`kasppg`) -> 403
        st_esc_tier, _, _ = _api(
            "/api/users",
            method="POST",
            token=kasppg_tok,
            payload={"username": "rogue_mitra", "role": "mitra", "password": "RoguePass123"},
        )
        assert st_esc_tier == 403

        # 4. 1-Click Rolling Ka. SPPG mitigation by Mitra -> immediately kills outgoing Ka. SPPG session (0-sec disconnect)
        assert _api("/api/recordings", token=kasppg_tok)[0] == 200
        st_roll, _, d_roll = _api(
            "/api/users/kasppg-rolling",
            method="POST",
            token=mitra_tok,
            payload={
                "action": "rotate",
                "username": "kasppg_baru",
                "new_display_name": "Bpk. Hendra (Ka. SPPG Baru)",
                "new_password": "KasppgNew456",
                "reset_delegation": True,
            },
        )
        assert st_roll == 200 and d_roll["revoked_sessions"] >= 1
        assert d_roll["kasppg_can_manage_staff"] is False
        assert "kasppg_lama" in d_roll["deactivated_previous"]

        # Outgoing Ka. SPPG's active session token AND login credentials are dead immediately!
        assert _api("/api/recordings", token=kasppg_tok)[0] == 401
        assert _api("/api/login", method="POST", payload={"username": "kasppg_lama", "password": "KasppgOld123"})[0] == 401

        # Incoming Ka. SPPG logs in cleanly
        st_new_k, _, d_new_k = _api("/api/login", method="POST", payload={"username": "kasppg_baru", "password": "KasppgNew456"})
        assert st_new_k == 200 and d_new_k["display_name"] == "Bpk. Hendra (Ka. SPPG Baru)"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_rbac_slice1_bola_camera_isolation_rtsp_redaction_kiosk_and_csrf(tmp_path: Path):
    """Verify BOLA camera/zone isolation, RTSP credential redaction, Kiosk elevate/lock, CF rate-limit & CSRF."""
    import importlib.util
    import json
    import re
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_rbac_s1b", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.SESSIONS_FILE = tmp_path / "sessions.json"
    mod.SNAP_DIR = tmp_path / "snaps"
    mod.RECORDINGS_DIR = tmp_path / "rec"
    mod.SNAP_DIR.mkdir(parents=True, exist_ok=True)
    (mod.RECORDINGS_DIR / "cam_masak").mkdir(parents=True, exist_ok=True)
    (mod.RECORDINGS_DIR / "cam_kantor").mkdir(parents=True, exist_ok=True)
    (mod.SNAP_DIR / "cam_masak.jpg").write_bytes(b"\xff\xd8\xff\xe0" + (b"\x22" * 600) + b"\xff\xd9")
    (mod.SNAP_DIR / "cam_kantor.jpg").write_bytes(b"\xff\xd8\xff\xe0" + (b"\x33" * 600) + b"\xff\xd9")
    (mod.RECORDINGS_DIR / "cam_masak" / "2026-12-19_08-00-00.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (mod.RECORDINGS_DIR / "cam_kantor" / "2026-12-19_08-00-00.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    mod.SESSIONS.clear()
    mod.LOGIN_ATTEMPTS.clear()

    mod.save_settings({"camera_zones": {"cam_masak": "masak", "cam_kantor": "luar"}})

    def _fake_mtx(method: str, path: str, payload=None):
        if path == "/v3/config/paths/list":
            return 200, {
                "items": [
                    {"name": "cam_masak", "source": "rtsp://admin:SuperSecretCam@192.168.1.51:554/live/ch00_0", "runOnInit": ""},
                    {"name": "cam_kantor", "source": "rtsp://admin:OfficeSecret@192.168.1.52:554/live/ch00_0", "runOnInit": ""},
                ]
            }
        if path == "/v3/paths/list":
            return 200, {"items": [{"name": "cam_masak", "ready": True, "readers": []}, {"name": "cam_kantor", "ready": True, "readers": []}]}
        return 200, {}

    mod.mtx_request = _fake_mtx
    admin_tok, _ = mod.create_session("admin", "teknisi")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.NVRHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"

        def _raw_req(path: str, method: str = "GET", headers: dict | None = None, body_bytes: bytes | None = None):
            req = urllib.request.Request(base + path, data=body_bytes, headers=headers or {}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    hmap = dict(resp.headers.items())
                    hmap["Set-Cookie"] = " | ".join(resp.headers.get_all("Set-Cookie") or [])
                    return resp.status, hmap, resp.read()
            except urllib.error.HTTPError as e:
                hmap = dict(e.headers.items())
                hmap["Set-Cookie"] = " | ".join(e.headers.get_all("Set-Cookie") or [])
                return e.code, hmap, e.read()

        # 1. Localhost Kiosk (no proxy headers): auto-logged-in as `kiosk`, RTSP secret redacted, destructive routes 403
        st_kme, _, b_kme = _raw_req("/api/me")
        kme = json.loads(b_kme.decode("utf-8"))
        assert st_kme == 200 and kme["authenticated"] is True and kme["is_kiosk"] is True and kme["role"] == "kiosk"

        st_kst, _, b_kst = _raw_req("/api/status")
        kst = json.loads(b_kst.decode("utf-8"))
        assert st_kst == 200 and len(kst["cameras"]) == 2
        assert "SuperSecretCam" not in b_kst.decode("utf-8")
        assert kst["cameras"][0]["source"] == ""

        # Kiosk cannot delete recording or view settings
        assert _raw_req("/api/settings")[0] == 403
        assert _raw_req("/api/recordings/cam_masak/2026-12-19_08-00-00.mp4", method="DELETE")[0] == 403

        # Kiosk Step-Up Elevate -> Teknisi -> then Lock back to Kiosk without losing 24/7 TV Wall!
        st_elev, hdr_elev, b_elev = _raw_req(
            "/api/login",
            method="POST",
            headers={"Content-Type": "application/json"},
            body_bytes=json.dumps({"username": "admin", "password": mod.NVR_PASS, "kiosk_elevate": True}).encode("utf-8"),
        )
        assert st_elev == 200 and json.loads(b_elev.decode("utf-8"))["elevated_kiosk"] is True
        elev_cookie = re.search(r"nvr_session=[a-f0-9]+", hdr_elev.get("Set-Cookie") or hdr_elev.get("set-cookie") or "").group(0)
        assert _raw_req("/api/settings", headers={"Cookie": elev_cookie})[0] == 200

        st_klock, hdr_klock, _ = _raw_req("/api/kiosk/lock", method="POST", headers={"Cookie": elev_cookie})
        assert st_klock == 200
        assert "nvr_kiosk_logout=1" not in (hdr_klock.get("Set-Cookie") or "")
        # Direct localhost immediately works as Kiosk again!
        assert json.loads(_raw_req("/api/me")[2].decode("utf-8"))["is_kiosk"] is True

        # 2. BOLA Camera & Zone Isolation for `akuntan` scoped to `zone:masak`
        st_ca, _, _ = _raw_req(
            "/api/users",
            method="POST",
            headers={"Cookie": f"nvr_session={admin_tok}", "Content-Type": "application/json", "X-Forwarded-For": "10.0.0.5"},
            body_bytes=json.dumps({
                "username": "akuntan1",
                "display_name": "Staf Akuntan",
                "role": "akuntan",
                "password": "AkuntanPass1",
                "allowed_cameras": ["zone:masak"],
            }).encode("utf-8"),
        )
        assert st_ca == 201

        _, hdr_ak, _ = _raw_req(
            "/api/login",
            method="POST",
            headers={"Content-Type": "application/json", "X-Forwarded-For": "10.0.0.8"},
            body_bytes=json.dumps({"username": "akuntan1", "password": "AkuntanPass1"}).encode("utf-8"),
        )
        ak_cookie = re.search(r"nvr_session=[a-f0-9]+", hdr_ak.get("Set-Cookie") or hdr_ak.get("set-cookie") or "").group(0)
        ak_hdr = {"Cookie": ak_cookie, "X-Forwarded-For": "10.0.0.8"}

        # Akuntan sees ONLY `cam_masak` (never `cam_kantor`) in `/api/status` & `/api/recordings`
        ak_cams = json.loads(_raw_req("/api/status", headers=ak_hdr)[2].decode("utf-8"))["cameras"]
        assert [c["name"] for c in ak_cams] == ["cam_masak"]
        assert "SuperSecretCam" not in json.dumps(ak_cams)

        ak_recs = json.loads(_raw_req("/api/recordings", headers=ak_hdr)[2].decode("utf-8"))["items"]
        assert all(r["camera"] == "cam_masak" for r in ak_recs) and len(ak_recs) == 1

        # Direct URL tampering (BOLA/IDOR) to `cam_kantor` snapshot/recording/PTZ/export is blocked with 403!
        assert _raw_req("/api/snapshot/cam_masak", headers=ak_hdr)[0] == 200
        assert _raw_req("/api/snapshot/cam_kantor", headers=ak_hdr)[0] == 403
        assert _raw_req("/recordings/cam_masak/2026-12-19_08-00-00.mp4", headers=ak_hdr)[0] == 200
        assert _raw_req("/recordings/cam_kantor/2026-12-19_08-00-00.mp4", headers=ak_hdr)[0] == 403
        assert _raw_req("/api/export-hour?camera=cam_masak&date=2026-12-19&hour=08", headers=ak_hdr)[0] == 403

        # 3. Cloudflare Tunnel per-IP rate limiting + HTTPS Secure cookie + CSRF block
        for _ in range(5):
            _raw_req(
                "/api/login",
                method="POST",
                headers={"Content-Type": "application/json", "CF-Connecting-IP": "198.51.100.200"},
                body_bytes=json.dumps({"username": "admin", "password": "wrong"}).encode("utf-8"),
            )
        assert _raw_req(
            "/api/login",
            method="POST",
            headers={"Content-Type": "application/json", "CF-Connecting-IP": "198.51.100.200"},
            body_bytes=json.dumps({"username": "admin", "password": mod.NVR_PASS}).encode("utf-8"),
        )[0] == 429

        # Different CF-Connecting-IP is NOT locked out, and HTTPS receives `Secure` cookie flag!
        st_cf_ok, hdr_cf_ok, _ = _raw_req(
            "/api/login",
            method="POST",
            headers={"Content-Type": "application/json", "CF-Connecting-IP": "203.0.113.55", "X-Forwarded-Proto": "https"},
            body_bytes=json.dumps({"username": "admin", "password": mod.NVR_PASS}).encode("utf-8"),
        )
        assert st_cf_ok == 200
        assert "Secure" in (hdr_cf_ok.get("Set-Cookie") or hdr_cf_ok.get("set-cookie") or "")

        # CSRF cross-site attempt with valid admin cookie MUST be rejected 403!
        st_csrf, _, _ = _raw_req(
            "/api/settings",
            method="POST",
            headers={
                "Cookie": f"nvr_session={admin_tok}",
                "X-Forwarded-For": "203.0.113.55",
                "Sec-Fetch-Site": "cross-site",
                "Content-Type": "application/json",
            },
            body_bytes=b'{"telegram_enabled": true}',
        )
        assert st_csrf == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_rbac_slice2_forensic_role_audit_log_visibility_and_csv_export(tmp_path: Path):
    """Verify append-only role-indexed audit_access.jsonl, dedup, DENY tracking, Tier 2 visibility ceiling & CSV export."""
    import importlib.util
    import json
    import os
    import re
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_rbac_s2", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.SESSIONS_FILE = tmp_path / "sessions.json"
    mod.SNAP_DIR = tmp_path / "snaps"
    mod.RECORDINGS_DIR = tmp_path / "rec"
    mod.SNAP_DIR.mkdir(parents=True, exist_ok=True)
    (mod.RECORDINGS_DIR / "cam_masak").mkdir(parents=True, exist_ok=True)
    (mod.SNAP_DIR / "cam_masak.jpg").write_bytes(b"\xff\xd8\xff\xe0" + (b"\x22" * 600) + b"\xff\xd9")
    (mod.SNAP_DIR / "cam_kantor.jpg").write_bytes(b"\xff\xd8\xff\xe0" + (b"\x33" * 600) + b"\xff\xd9")
    (mod.RECORDINGS_DIR / "cam_masak" / "2026-12-19_09-00-00.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + (b"\x00" * 128))
    mod.SESSIONS.clear()
    mod.LOGIN_ATTEMPTS.clear()
    mod._AUDIT_DEDUP_CACHE.clear()
    mod.mtx_request = lambda method, path, payload=None: (200, {"items": []})

    # Formula injection guard check
    assert mod._csv_safe_cell("=CMD|' /C calc'!A0").startswith("'=")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.NVRHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"

        def _req(path: str, method: str = "GET", token: str | None = None, payload: dict | None = None, extra_hdr: dict | None = None):
            hdrs = {
                "CF-Connecting-IP": "114.122.10.25",
                "User-Agent": "Mozilla/5.0 (Linux; Android 15) Chrome/131.0",
                "X-Requested-With": "NVR-Web",
            }
            if token:
                hdrs["Cookie"] = f"nvr_session={token}"
            if extra_hdr:
                hdrs.update(extra_hdr)
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    hmap = dict(resp.headers.items())
                    hmap["Set-Cookie"] = " | ".join(resp.headers.get_all("Set-Cookie") or [])
                    return resp.status, hmap, resp.read()
            except urllib.error.HTTPError as e:
                hmap = dict(e.headers.items())
                hmap["Set-Cookie"] = " | ".join(e.headers.get_all("Set-Cookie") or [])
                return e.code, hmap, e.read()

        def _tok(hdrs: dict) -> str:
            m = re.search(r"nvr_session=([a-f0-9]+)", hdrs.get("Set-Cookie") or "")
            return m.group(1) if m else ""

        # Teknisi logs in & creates `kasppg` and `akuntan`
        _, h_tek, _ = _req("/api/login", method="POST", payload={"username": "admin", "password": mod.NVR_PASS})
        tek_tok = _tok(h_tek)
        assert tek_tok

        assert _req("/api/users", method="POST", token=tek_tok, payload={
            "username": "ka_sppg", "display_name": "Ibu Sari (Ka. SPPG)", "role": "kasppg", "password": "KasppgPass1"
        })[0] == 201
        assert _req("/api/users", method="POST", token=tek_tok, payload={
            "username": "akun_dapur", "display_name": "Budi Akuntan", "role": "akuntan", "password": "AkunPass1",
            "allowed_cameras": ["cam_masak"],
        })[0] == 201

        _, h_ka, _ = _req("/api/login", method="POST", payload={"username": "ka_sppg", "password": "KasppgPass1"})
        ka_tok = _tok(h_ka)
        _, h_ak, _ = _req("/api/login", method="POST", payload={"username": "akun_dapur", "password": "AkunPass1"})
        ak_tok = _tok(h_ak)

        # 1. Akuntan polls `/api/status` 4 times -> smart 300s dedup writes ONLY 1 DASHBOARD_VIEW entry!
        for _ in range(4):
            assert _req("/api/status", token=ak_tok)[0] == 200

        # Akuntan plays allowed recording (2 range chunks -> deduplicated to 1 PLAYBACK_OPEN)
        assert _req("/recordings/cam_masak/2026-12-19_09-00-00.mp4", token=ak_tok, extra_hdr={"Range": "bytes=0-31"})[0] in (200, 206)
        assert _req("/recordings/cam_masak/2026-12-19_09-00-00.mp4", token=ak_tok, extra_hdr={"Range": "bytes=32-63"})[0] in (200, 206)

        # 2. Akuntan commits 2 violations: forbidden camera & forbidden delete -> both MUST be logged as DENY!
        assert _req("/api/snapshot/cam_kantor", token=ak_tok)[0] == 403
        assert _req("/api/recordings/cam_masak/2026-12-19_09-00-00.mp4", method="DELETE", token=ak_tok)[0] == 403
        assert _req("/api/audit-log", token=ak_tok)[0] == 403

        # 3. Audit log file permissions (`0o600` on Linux) & Immutability (no DELETE endpoint)
        audit_fp = tmp_path / "audit_access.jsonl"
        assert audit_fp.is_file()
        if os.name == "posix":
            assert (audit_fp.stat().st_mode & 0o777) == 0o600
        assert _req("/api/audit-log", method="DELETE", token=tek_tok)[0] == 404

        # 4. Visibility Ceiling: Ka. SPPG denied when `kasppg_can_manage_staff` is False; sees ONLY Tier 3 when True!
        assert _req("/api/audit-log", token=ka_tok)[0] == 403
        assert _req("/api/settings", method="POST", token=tek_tok, payload={"kasppg_can_manage_staff": True})[0] == 200

        st_ka_log, _, b_ka_log = _req("/api/audit-log", token=ka_tok)
        ka_log = json.loads(b_ka_log.decode("utf-8"))
        assert st_ka_log == 200 and ka_log["scope"] == "tier3_staff"
        assert all(item["actor_role"] in mod.TIER3_STAFF_ROLES for item in ka_log["items"])

        # 5. Teknisi / Mitra sees ALL roles, accurate dedup counts, DENY filter, and CSV forensic export!
        st_all, _, b_all = _req("/api/audit-log", token=tek_tok)
        all_log = json.loads(b_all.decode("utf-8"))
        assert st_all == 200 and all_log["scope"] == "all"
        assert "teknisi" in all_log["summary"]["by_role"] and "akuntan" in all_log["summary"]["by_role"]

        ak_dash = [i for i in all_log["items"] if i["actor_user"] == "akun_dapur" and i["action"] == "DASHBOARD_VIEW"]
        ak_play = [i for i in all_log["items"] if i["actor_user"] == "akun_dapur" and i["action"] == "PLAYBACK_OPEN"]
        assert len(ak_dash) == 1, "Repeated 5s status polls must deduplicate within 300s window"
        assert len(ak_play) == 1, "Byte-range scrubbing chunks must not duplicate PLAYBACK_OPEN"

        st_deny, _, b_deny = _req("/api/audit-log?role=akuntan&result=DENY", token=tek_tok)
        deny_items = json.loads(b_deny.decode("utf-8"))["items"]
        assert st_deny == 200 and len(deny_items) >= 3
        assert any(i["action"] == "CAMERA_ACCESS_DENIED" and i["target"] == "cam_kantor" for i in deny_items)
        assert all(i["channel"] == "CLOUDFLARE_WAN" and i["device"] == "Android/Chrome" for i in deny_items)

        # Export CSV
        st_csv, hdr_csv, b_csv = _req("/api/audit-log/export.csv?role=akuntan", token=tek_tok)
        csv_txt = b_csv.decode("utf-8")
        assert st_csv == 200 and "text/csv" in (hdr_csv.get("Content-Type") or "")
        assert "Waktu,Role,Jabatan,Tier,Username" in csv_txt
        assert "CAMERA_ACCESS_DENIED" in csv_txt and "Budi Akuntan" in csv_txt

        # 6. The export action itself is audited & query limit is enforced
        st_exp, _, b_exp = _req("/api/audit-log?action=AUDIT_CSV_EXPORT&limit=1", token=tek_tok)
        exp_items = json.loads(b_exp.decode("utf-8"))["items"]
        assert st_exp == 200 and len(exp_items) == 1
        assert exp_items[0]["action"] == "AUDIT_CSV_EXPORT" and exp_items[0]["actor_role"] == "teknisi"

        # 7. Failed login is logged as DENY (role anonymous) without ever leaking the password
        assert _req("/api/login", method="POST", payload={"username": "akun_dapur", "password": "SalahTotal1"})[0] == 401
        st_lf, _, b_lf = _req("/api/audit-log?action=LOGIN_FAIL&user=akun_dapur", token=tek_tok)
        lf_items = json.loads(b_lf.decode("utf-8"))["items"]
        assert st_lf == 200 and lf_items
        assert lf_items[0]["result"] == "DENY" and lf_items[0]["actor_role"] == "anonymous"
        assert "SalahTotal1" not in json.dumps(lf_items)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_rbac_slice2_audit_rotation_chmod_channel_and_filters(tmp_path: Path):
    """Regression audit: strict max_entries rotation, 0o600 hardening, LAN channel spoof guard, filters & CSV safety."""
    import importlib.util
    import json
    import os
    import platform
    from email.message import Message

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_rbac_s2_audit_fix", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    afile = tmp_path / "audit_access.jsonl"
    arch = tmp_path / "audit_access.jsonl.1"
    mod.AUDIT_LOG_FILE = afile
    mod._AUDIT_DEDUP_CACHE.clear()
    mod._AUDIT_LINE_COUNT = None
    mod._AUDIT_COUNT_PATH = ""

    # 1. Channel attribution cannot be spoofed by LAN clients sending forwarding headers
    h_lan = object.__new__(mod.NVRHandler)
    h_lan.headers = Message()
    h_lan.headers["CF-Connecting-IP"] = "203.0.113.77"
    h_lan.headers["X-Forwarded-For"] = "203.0.113.77"
    h_lan.client_address = ("192.168.10.55", 51000)
    assert h_lan._access_channel_and_ip() == ("LAN", "192.168.10.55")

    h_loop = object.__new__(mod.NVRHandler)
    h_loop.headers = Message()
    h_loop.headers["CF-Connecting-IP"] = "203.0.113.77"
    h_loop.client_address = ("127.0.0.1", 51000)
    assert h_loop._access_channel_and_ip() == ("CLOUDFLARE_WAN", "203.0.113.77")

    # 2. Strict rotation at max_entries + permission hardening on pre-existing loose file
    cap = mod.get_rbac_policy()["audit_max_entries"]
    assert 100 <= cap <= 10000
    base = {
        "ts": "2026-12-19 09:00:00",
        "epoch": 1.0,
        "actor_user": "staf_lama",
        "actor_name": "Staf Lama",
        "actor_role": "akuntan",
        "actor_role_label": "Akuntan",
        "actor_tier": 3,
        "action": "DASHBOARD_VIEW",
        "result": "ALLOW",
        "client_ip": "192.168.10.20",
        "channel": "LAN",
        "device": "Android/Chrome",
        "detail": "ok",
    }
    seeded = "\n".join(json.dumps({**base, "target": f"cam_{i}"}) for i in range(cap)) + "\n"
    afile.write_text(seeded, encoding="utf-8")
    os.chmod(afile, 0o664)

    ctx_mitra = {
        "user": "mitra_satu",
        "display_name": "Mitra Satu",
        "role": "mitra",
        "role_label": "Mitra / Owner",
        "tier": 1,
        "permissions": ["audit:view_all"],
    }
    ev1 = mod.record_access_audit(
        ctx=ctx_mitra,
        action="SETTINGS_UPDATE",
        target="=cmd|' /C calc'!A0",
        result="ALLOW",
        client_ip="192.168.10.55",
        channel="LAN",
        device="Android/Chrome",
        detail="+SUM(1,2)",
    )
    assert ev1 is not None
    assert arch.is_file() and len(arch.read_text(encoding="utf-8").splitlines()) == cap
    active_lines = afile.read_text(encoding="utf-8").splitlines()
    assert len(active_lines) == 1, "Rotation must happen before appending so active file never exceeds max_entries"
    if platform.system() != "Windows":
        assert (afile.stat().st_mode & 0o777) == 0o600
        assert (arch.stat().st_mode & 0o777) == 0o600

    # Second DENY write stays in active file (no duplicate archive)
    mod.record_access_audit(
        ctx=ctx_mitra,
        action="LOGIN_FAIL",
        target="mitra_satu",
        result="DENY",
        client_ip="192.168.10.55",
        channel="LAN",
        device="Android/Chrome",
        detail="reason=invalid remaining=4",
    )
    assert len(afile.read_text(encoding="utf-8").splitlines()) == 2

    # 3. Filters, limit, malformed-line tolerance, visibility ceiling & CSV formula injection
    with afile.open("a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")

    res_action = mod.query_access_audit({"permissions": ["audit:view_all"]}, action_filter="settings")
    assert len(res_action["items"]) == 1 and res_action["items"][0]["target"] == "=cmd|' /C calc'!A0"

    res_deny = mod.query_access_audit(
        {"permissions": ["audit:view_all"]}, result_filter="DENY", user_filter="mitra_satu"
    )
    assert [i["action"] for i in res_deny["items"]] == ["LOGIN_FAIL"]

    res_q = mod.query_access_audit({"permissions": ["audit:view_all"]}, search_q="sum(1,2)")
    assert len(res_q["items"]) == 1 and res_q["items"][0]["action"] == "SETTINGS_UPDATE"

    res_lim = mod.query_access_audit({"permissions": ["audit:view_all"]}, limit=1)
    assert len(res_lim["items"]) == 1 and res_lim["items"][0]["action"] == "LOGIN_FAIL"

    res_staff = mod.query_access_audit({"permissions": ["audit:view_staff"]}, limit=cap)
    assert res_staff["scope"] == "tier3_staff"
    assert all(i["actor_role"] == "akuntan" for i in res_staff["items"]) and res_staff["items"]
    assert len(mod.query_access_audit({"permissions": ["audit:view_staff"]}, role_filter="mitra")["items"]) == 0

    csv_txt = mod.export_access_audit_csv(res_action["items"]).decode("utf-8")
    assert "'=cmd|' /C calc'!A0" in csv_txt
    assert "'+SUM(1,2)" in csv_txt

    try:
        mod.query_access_audit({"permissions": []})
    except PermissionError:
        pass
    else:
        raise AssertionError("query_access_audit must reject actors without audit permissions")


def test_rbac_slice3_ui_markers_adaptive_controls_and_audit_viewer():
    """Static contract check: Slice 3 adaptive RBAC UI, rolling card, permission matrix & audit viewer."""
    html = Path("/home/rsakti/bgn-nvr-suite/nvr-web/index.html").read_text(encoding="utf-8")
    # apiFetch attaches CSRF marker & same-origin credentials; no raw API fetch left
    assert "async function apiFetch(url, options = {})" in html
    assert "headers.set('X-Requested-With', 'NVR-Web')" in html
    assert "credentials: 'same-origin'" in html
    assert "await fetch('/api/" not in html
    for fn in (
        "applyRoleCapabilities", "canAccessTab", "hasPerm", "hasAnyPerm",
        "openPasswordModal", "submitPasswordModal", "closePasswordModal",
        "openKioskElevateModal", "submitKioskElevate", "lockBackToKiosk",
        "saveWizardProtection", "loadAccessPanel", "loadAccessUsers",
        "renderAccessUsers", "editAccessUser", "saveAccessUser",
        "resetAccessUserForm", "applyRolePresetToUser", "onAccessRoleChange",
        "syncAccessZoneChips", "toggleZoneToken", "toggleKasppgDelegation",
        "rotateKasppg", "freezeKasppg", "renderRoleDefaultsEditor",
        "saveRoleDefaults", "resetRoleDefaults", "loadAuditLog",
        "renderAuditLog", "renderAuditRoleChips", "debouncedAuditSearch",
    ):
        assert f"function {fn}(" in html, f"missing JS function {fn}"
    # Adaptive CSS guards
    for css in (
        "body.no-ptz .ptz-pad",
        "body.no-rec-delete .rec-del-btn",
        "body.no-rec-export .rec-export-ctrl",
        "body.no-priority .priority-manage-ctrl",
        "body.no-hd #btn-hero-hd",
        "body.no-audio #btn-hero-audio",
        ".audit-row-deny",
    ):
        assert css in html, f"missing CSS guard {css}"
    # Slice 3 UI markup anchors
    for marker in (
        'id="password-modal"', 'id="kiosk-elevate-modal"', 'id="role-badge"',
        'id="btn-password"', 'id="btn-kiosk-elevate"', 'id="btn-kiosk-lock"',
        'data-tab="access"', 'id="access-delegation-banner"',
        'id="access-rolling-card"', 'id="kasppg-delegation-toggle"',
        'id="access-users-panel"', 'id="access-users-tbody"',
        'id="access-u-role"', 'id="access-u-perms"', 'id="access-u-zone-chips"',
        'id="access-role-matrix-panel"', 'id="access-rd-role"', 'id="access-rd-perms"',
        'id="access-audit-panel"', 'id="audit-role-chips"',
        'id="audit-deny-only"', 'id="audit-deny-chip-count"', 'id="audit-search"',
        'id="audit-tbody"', 'id="btn-audit-csv"',
        'id="wizard-protect-lan"', 'onclick="saveWizardProtection()"',
        "priority-manage-ctrl", "rec-export-ctrl", "rec-del-btn",
    ):
        assert marker in html, f"missing markup marker {marker}"
    # Markup handler references are all defined
    import re
    js_keywords = {"if", "return", "void", "event", "this", "confirm", "alert"}
    handlers = set(re.findall(r'on(?:click|change|input|toggle)="([a-zA-Z_][a-zA-Z0-9_]*)\(', html))
    for h in handlers - js_keywords:
        assert f"function {h}(" in html, f"handler {h} referenced but undefined"


def test_rbac_slice3_governance_audit_password_kiosk_and_wizard_toggle_e2e(tmp_path: Path):
    """Live HTTP E2E: /api/me metadata, kasppg delegation, role-defaults, rolling/freeze, password, kiosk step-up/lock, audit & CSV."""
    import importlib.util
    import json
    import re
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_rbac_s3", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.SESSIONS_FILE = tmp_path / "sessions.json"
    mod.RECORDINGS_DIR = tmp_path / "rec"
    mod.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    mod.SESSIONS.clear()
    mod.LOGIN_ATTEMPTS.clear()

    tech_tok, _ = mod.create_session(username=mod.NVR_USER, role="teknisi")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.NVRHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        def _api(path: str, method: str = "GET", token: str | None = None, payload: dict | None = None, local: bool = False):
            hdrs = {"X-Requested-With": "NVR-Web"}
            if not local:
                hdrs["X-Forwarded-For"] = "198.51.100.20"
            if token:
                hdrs["Cookie"] = f"nvr_session={token}"
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    hmap = dict(resp.headers.items())
                    hmap["Set-Cookie"] = " | ".join(resp.headers.get_all("Set-Cookie") or [])
                    raw = resp.read().decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(raw) if raw else {}
                    except Exception:
                        parsed = {"raw": raw}
                    return resp.status, hmap, parsed
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = {"raw": raw}
                hmap = dict(exc.headers.items())
                hmap["Set-Cookie"] = " | ".join(exc.headers.get_all("Set-Cookie") or [])
                return exc.code, hmap, parsed

        def _cookie_token(hdrs: dict) -> str:
            sc = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
            m = re.search(r"nvr_session=([a-f0-9]+)", sc)
            return m.group(1) if m else ""

        # 1. /api/me exposes Slice 3 metadata (14 perms, 8 roles, 10 BGN zones, wizard flag)
        st, _, me = _api("/api/me", token=tech_tok)
        assert st == 200 and me["authenticated"] is True
        assert len(me["all_permissions"]) == 14
        assert len(me["roles_catalog"]) == 8
        assert len(me["bgn_zones"]) == 10
        assert me["wizard_protect_lan"] is False
        assert me["kasppg_can_manage_staff"] is False
        assert me["roles_catalog"]["kasppg"]["tier"] == 2
        assert me["roles_catalog"]["security"]["tier"] == 3

        # 2. Create kasppg & ahli_gizi, login both
        st, _, d_k = _api("/api/users", method="POST", token=tech_tok, payload={
            "username": "kasppg_s3", "display_name": "Ka SPPG S3", "role": "kasppg",
            "password": "KasppgS3Pass1", "allowed_cameras": ["cam_01", "cam_02"],
        })
        assert st == 201 and d_k["user"]["role"] == "kasppg"
        st, _, d_g = _api("/api/users", method="POST", token=tech_tok, payload={
            "username": "gizi_s3", "display_name": "Ahli Gizi S3", "role": "ahli_gizi",
            "password": "GiziS3Pass1", "allowed_cameras": ["zone:masak"],
        })
        assert st == 201
        st, hdr_k, _ = _api("/api/login", method="POST", payload={"username": "kasppg_s3", "password": "KasppgS3Pass1"})
        assert st == 200
        kasppg_tok = _cookie_token(hdr_k)
        assert kasppg_tok
        st, hdr_g, d_gl = _api("/api/login", method="POST", payload={"username": "gizi_s3", "password": "GiziS3Pass1"})
        assert st == 200 and d_gl["role"] == "ahli_gizi"
        gizi_tok = _cookie_token(hdr_g)
        assert gizi_tok

        # 2b. Successful user update emits USER_UPDATE audit entry
        st, _, d_upd = _api("/api/users/gizi_s3", method="PUT", token=tech_tok, payload={
            "display_name": "Ahli Gizi S3 Updated",
            "permissions": ["live:view", "recordings:view"],
            "allowed_cameras": ["zone:masak"],
        })
        assert st == 200 and d_upd["user"]["display_name"] == "Ahli Gizi S3 Updated"

        # 3. Delegation toggle via /api/settings (also wizard_protect_lan toggle)
        assert _api("/api/users", token=kasppg_tok)[0] == 403
        st, _, d_set = _api("/api/settings", method="POST", token=tech_tok, payload={
            "kasppg_can_manage_staff": True, "wizard_protect_lan": True,
        })
        assert st == 200 and d_set["settings"]["kasppg_can_manage_staff"] is True
        assert d_set["settings"]["wizard_protect_lan"] is True
        assert _api("/api/me", token=tech_tok)[2]["wizard_protect_lan"] is True

        st, _, d_kusers = _api("/api/users", token=kasppg_tok)
        assert st == 200 and d_kusers["manage_scope"] == "tier3_staff"
        assert all(u["role"] in {"ahli_gizi", "akuntan", "admin_kantor", "aslap", "security"} for u in d_kusers["users"])
        assert "users:manage_staff" in d_kusers["actor_ceiling_permissions"]
        assert "recordings:delete" not in d_kusers["actor_ceiling_permissions"]
        assert d_kusers["actor_allowed_cameras"] == ["cam_01", "cam_02"]

        # Delegated kasppg can create Tier 3 within ceiling; privilege escalation blocked
        st, _, d_staff = _api("/api/users", method="POST", token=kasppg_tok, payload={
            "username": "staff_s3", "display_name": "Admin Kantor S3", "role": "admin_kantor",
            "password": "StaffS3Pass1", "permissions": ["live:view", "recordings:view"],
            "allowed_cameras": ["cam_01"],
        })
        assert st == 201 and d_staff["user"]["effective_permissions"] == ["live:view", "recordings:view"]
        st, _, _ = _api("/api/users/staff_s3", method="PUT", token=kasppg_tok, payload={
            "permissions": ["live:view", "recordings:delete"],
        })
        assert st == 403
        # Role defaults endpoint is Tier-1 only
        assert _api("/api/users/role-defaults", method="POST", token=kasppg_tok, payload={
            "role": "security", "permissions": ["live:view"],
        })[0] == 403

        # Delegated kasppg audit visibility is Tier 3 only and includes ahli_gizi login
        st, _, d_kaud = _api("/api/audit-log?limit=100", token=kasppg_tok)
        assert st == 200 and d_kaud["scope"] == "tier3_staff"
        assert all(it["actor_role"] in {"ahli_gizi", "akuntan", "admin_kantor", "aslap", "security"} for it in d_kaud["items"])
        assert any(it["actor_role"] == "ahli_gizi" for it in d_kaud["items"])
        assert not any(it["actor_role"] in {"mitra", "teknisi", "kasppg"} for it in d_kaud["items"])

        # 4. Role default matrix (Tier 1) -> inherited by new staff, then reset
        st, _, d_rd = _api("/api/users/role-defaults", method="POST", token=tech_tok, payload={
            "role": "security", "permissions": ["live:view", "live:hd", "ptz:control"],
            "allowed_cameras": ["zone:luar"],
        })
        assert st == 200 and d_rd["role_defaults"]["security"]["permissions"] == ["live:view", "live:hd", "ptz:control"]
        st, _, d_sec = _api("/api/users", method="POST", token=tech_tok, payload={
            "username": "security_s3", "display_name": "Security S3", "role": "security",
            "password": "SecS3Pass1", "allowed_cameras": ["zone:luar"],
        })
        assert st == 201
        assert d_sec["user"]["custom_permissions"] is None
        assert d_sec["user"]["effective_permissions"] == ["live:view", "live:hd", "ptz:control"]
        st, _, d_rd_reset = _api("/api/users/role-defaults", method="POST", token=tech_tok, payload={
            "role": "security", "reset": True,
        })
        assert st == 200 and "security" not in d_rd_reset["role_defaults"]

        # 5. Rolling Ka. SPPG -> instant revocation of outgoing session & delegation reset
        st, _, d_roll = _api("/api/users/kasppg-rolling", method="POST", token=tech_tok, payload={
            "action": "rotate", "username": "kasppg_s3_baru",
            "new_display_name": "Ka SPPG Baru S3", "new_password": "KasppgBaruS3!",
            "allowed_cameras": ["cam_01"], "reset_delegation": True,
        })
        assert st == 200 and d_roll["revoked_sessions"] >= 1
        assert "kasppg_s3" in d_roll["deactivated_previous"]
        assert d_roll["kasppg_can_manage_staff"] is False
        # Old outgoing session is dead immediately (remote request -> 401, not kiosk fallback)
        assert _api("/api/recordings", token=kasppg_tok)[0] == 401
        assert _api("/api/login", method="POST", payload={"username": "kasppg_s3", "password": "KasppgS3Pass1"})[0] == 401
        # New kasppg can login, then freeze blocks it & revokes sessions
        st, hdr_kb, _ = _api("/api/login", method="POST", payload={"username": "kasppg_s3_baru", "password": "KasppgBaruS3!"})
        assert st == 200
        kasppg_baru_tok = _cookie_token(hdr_kb)
        st, _, d_freeze = _api("/api/users/kasppg-rolling", method="POST", token=tech_tok, payload={
            "action": "freeze", "reset_delegation": True,
        })
        assert st == 200 and d_freeze["action"] == "freeze"
        assert "kasppg_s3_baru" in d_freeze["frozen_accounts"]
        assert d_freeze["revoked_sessions"] >= 1 and d_freeze["kasppg_can_manage_staff"] is False
        assert _api("/api/recordings", token=kasppg_baru_tok)[0] == 401
        assert _api("/api/login", method="POST", payload={"username": "kasppg_s3_baru", "password": "KasppgBaruS3!"})[0] == 401

        # 6. Self-service password modal endpoint + session cookie rotation
        st, hdr_s, _ = _api("/api/login", method="POST", payload={"username": "security_s3", "password": "SecS3Pass1"})
        assert st == 200
        sec_tok = _cookie_token(hdr_s)
        st, _, _ = _api("/api/me/password", method="POST", token=sec_tok, payload={
            "old_password": "WrongPassword", "new_password": "SecS3NewPass2",
        })
        assert st == 400
        st, hdr_pw, d_pw = _api("/api/me/password", method="POST", token=sec_tok, payload={
            "old_password": "SecS3Pass1", "new_password": "SecS3NewPass2",
        })
        assert st == 200 and d_pw["ok"] is True
        sec_tok_new = _cookie_token(hdr_pw)
        assert sec_tok_new and sec_tok_new != sec_tok
        assert _api("/api/recordings", token=sec_tok)[0] == 401
        assert _api("/api/recordings", token=sec_tok_new)[0] == 200

        # 7. Kiosk Step-Up login (localhost) & lock-back returns session revoked
        st, hdr_ke, d_ke = _api("/api/login", method="POST", local=True, payload={
            "username": "security_s3", "password": "SecS3NewPass2", "kiosk_elevate": True,
        })
        assert st == 200 and d_ke["elevated_kiosk"] is True
        ke_tok = _cookie_token(hdr_ke)
        assert ke_tok
        st, _, me_ke = _api("/api/me", token=ke_tok)
        assert st == 200 and me_ke["elevated_kiosk"] is True and me_ke["role"] == "security"
        st, _, d_lock = _api("/api/kiosk/lock", method="POST", token=ke_tok, local=True, payload={})
        assert st == 200 and d_lock["mode"] == "kiosk"
        assert _api("/api/recordings", token=ke_tok)[0] == 401

        # 8. Forensic audit viewer query, DENY filter, canonical actions & CSV export
        st, _, d_aud = _api("/api/audit-log?limit=500", token=tech_tok)
        assert st == 200 and d_aud["scope"] == "all" and d_aud["items"]
        actions = {it["action"] for it in d_aud["items"]}
        for expected_action in (
            "USER_CREATE", "USER_UPDATE", "PRIVILEGE_ESCALATION_BLOCKED",
            "KASPPG_ROLLING_ROTATE", "KASPPG_ROLLING_FREEZE", "ROLE_DEFAULTS_UPDATE",
            "PASSWORD_CHANGE", "KIOSK_STEPUP", "KIOSK_LOCK", "LOGIN_OK", "LOGIN_FAIL",
            "SETTINGS_UPDATE", "ACCESS_DENIED",
        ):
            assert expected_action in actions, f"missing audit action {expected_action}"
        assert all(k in d_aud["items"][0] for k in (
            "ts", "actor_user", "actor_name", "actor_role", "actor_role_label",
            "actor_tier", "action", "target", "result", "client_ip", "channel", "device", "detail",
        ))
        st, _, d_deny = _api("/api/audit-log?result=DENY&limit=100", token=tech_tok)
        assert st == 200 and d_deny["items"]
        assert all(it["result"] == "DENY" for it in d_deny["items"])
        assert any(it["action"] == "ACCESS_DENIED" for it in d_deny["items"])
        st_csv, hdr_csv, d_csv = _api("/api/audit-log/export.csv?result=DENY", token=tech_tok)
        assert st_csv == 200
        csv_text = d_csv.get("raw", "")
        assert csv_text.startswith("Waktu,Role,Jabatan,Tier,Username,Nama_Pejabat_Staf,Aksi,Target,Hasil,")
        assert ",DENY," in csv_text and ",ALLOW," not in csv_text
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_rbac_slice3_wizard_sso_guard_opt_in(tmp_path: Path, monkeypatch):
    """Wizard :8090 SSO guard is opt-in, allows teknisi/mitra nvr_session, keeps /api/diagnostics public."""
    import json
    import time
    import wizard.app as wapp

    nvr_dir = tmp_path / "nvr-web"
    nvr_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    sessions = {
        "tok_tek": {"user": "teknisi1", "role": "teknisi", "exp": now + 3600, "elevated_kiosk": False},
        "tok_mitra": {"user": "mitra1", "role": "mitra", "exp": now + 3600, "elevated_kiosk": False},
        "tok_kasppg": {"user": "kasppg1", "role": "kasppg", "exp": now + 3600, "elevated_kiosk": False},
        "tok_expired": {"user": "teknisi1", "role": "teknisi", "exp": now - 30, "elevated_kiosk": False},
        "tok_disabled": {"user": "teknisi_dis", "role": "teknisi", "exp": now + 3600, "elevated_kiosk": False},
        "tok_tenure_exp": {"user": "teknisi_exp", "role": "teknisi", "exp": now + 3600, "elevated_kiosk": False},
        "tok_legacy_scalar": now + 3600,
    }
    users = {
        "users": {
            "admin": {"username": "admin", "role": "teknisi", "enabled": True},
            "teknisi1": {"username": "teknisi1", "role": "teknisi", "enabled": True},
            "mitra1": {"username": "mitra1", "role": "mitra", "enabled": True},
            "kasppg1": {"username": "kasppg1", "role": "kasppg", "enabled": True},
            "teknisi_dis": {"username": "teknisi_dis", "role": "teknisi", "enabled": False},
            "teknisi_exp": {"username": "teknisi_exp", "role": "teknisi", "enabled": True, "valid_until": "2000-01-01"},
        }
    }
    (nvr_dir / "sessions.json").write_text(json.dumps(sessions), encoding="utf-8")
    (nvr_dir / "users.json").write_text(json.dumps(users), encoding="utf-8")
    (nvr_dir / "settings.json").write_text(json.dumps({"wizard_protect_lan": True}), encoding="utf-8")
    monkeypatch.setattr(wapp, "BASE_DIR", tmp_path)

    client = TestClient(wapp.app)
    # Readiness ping stays public even when protection is ON
    r_diag = client.get("/api/diagnostics")
    assert r_diag.status_code == 200 and "cpu_cores" in r_diag.json()
    r_diag_cookie = client.get("/api/diagnostics", cookies={"nvr_session": "tok_kasppg"})
    assert r_diag_cookie.status_code == 200

    # Unauthenticated page/API blocked with 401 HTML / JSON
    r_home_anon = client.get("/")
    assert r_home_anon.status_code == 401
    assert "SSO" in r_home_anon.text and "401" in r_home_anon.text
    r_api_anon = client.get("/api/kitchens")
    assert r_api_anon.status_code == 401
    assert r_api_anon.json().get("ok") is False

    # Disallowed/non-Tier1 roles are blocked (even though cookie itself is valid NVR session)
    for bad_tok in ("tok_kasppg", "tok_expired", "tok_disabled", "tok_tenure_exp"):
        assert client.get("/", cookies={"nvr_session": bad_tok}).status_code == 401, bad_tok
        assert client.get("/api/kitchens", cookies={"nvr_session": bad_tok}).status_code == 401, bad_tok

    # Allowed teknisi & mitra (and legacy scalar teknisi session) pass SSO without re-login
    r_home_tek = client.get("/", cookies={"nvr_session": "tok_tek"})
    assert r_home_tek.status_code == 200 and "BGN NVR Suite" in r_home_tek.text
    r_home_mitra = client.get("/", cookies={"nvr_session": "tok_mitra"})
    assert r_home_mitra.status_code == 200
    assert client.get("/api/kitchens", cookies={"nvr_session": "tok_tek"}).status_code == 200
    assert client.get("/api/kitchens", cookies={"nvr_session": "tok_legacy_scalar"}).status_code == 200

    # Runtime opt-out restores open LAN wizard without restart
    (nvr_dir / "settings.json").write_text(json.dumps({"wizard_protect_lan": False}), encoding="utf-8")
    assert client.get("/").status_code == 200
    assert client.get("/api/kitchens").status_code == 200


def test_ip_mitigation_slice1_rtsp_keys_and_auto_mac(tmp_path):
    """Slice 1: verify main_rtsp/sub_rtsp are reconciled (Bug #1) and _upsert_camera_in_suite_config persists MAC (Bug #2)."""
    import importlib.util
    import json

    srv_path = Path(__file__).resolve().parent.parent / "nvr-web" / "server.py"
    spec = importlib.util.spec_from_file_location("nvr_web_server_s1", srv_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cfg_file = tmp_path / "nvr_config.json"
    yml_file = tmp_path / "mediamtx.generated.yml"
    cfg_file.write_text(
        json.dumps(
            {
                "sppg_id": "DEMO0003",
                "kitchen_name": "Demo Site C",
                "cameras": [
                    {
                        "name": "cam_01",
                        "display_name": "Kamera 1",
                        "ip": "192.168.1.3",
                        "mac": "c8:22:02:61:6d:5a",
                        "main_rtsp": "rtsp://192.168.1.3:554/user=admin&password=&channel=1&stream=0.sdp",
                        "sub_rtsp": "rtsp://192.168.1.3:554/user=admin&password=&channel=1&stream=1.sdp",
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    yml_file.write_text(
        "paths:\n  cam_01:\n    runOnInit: ffmpeg -i rtsp://192.168.1.3:554/user=admin&password=&channel=1&stream=0.sdp\n",
        encoding="utf-8",
    )

    mod.CONFIG_FILE = cfg_file
    mod.MEDIAMTX_YML = yml_file
    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.RECONCILE_LOG_FILE = tmp_path / "reconcile.json"
    mod._RECONCILE_LAST_BY_CAM.clear()
    mod.save_settings({"reconcile_enabled": True})

    # Bug #1: reconcile must update main_rtsp & sub_rtsp (not leave stale old IP)
    res = mod.reconcile_camera_ips_by_mac(
        force=True,
        arp_reader=lambda: {"c8:22:02:61:6d:5a": "192.168.1.55"},
        arp_sweeper=lambda p: None,
        port_checker=lambda ip, port: True,
        mtx_requester=lambda m, p, d=None: (200, {"items": []}),
    )
    assert res["updated_count"] == 1
    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    cam1 = saved["cameras"][0]
    assert cam1["ip"] == "192.168.1.55"
    assert "192.168.1.55:554" in cam1["main_rtsp"]
    assert "192.168.1.55:554" in cam1["sub_rtsp"]
    assert "192.168.1.3" not in cam1["main_rtsp"]

    # Bug #2: adding a camera via Web UI helper auto-resolves MAC from ARP and writes to nvr_config.json
    probed: list[tuple[str, int]] = []
    arp_calls = {"n": 0}

    def fake_arp():
        arp_calls["n"] += 1
        # Simulate ARP cache miss on first call, hit after TCP probe
        if arp_calls["n"] == 1:
            return {}
        return {"c8:22:02:99:aa:bb": "192.168.1.77"}

    entry = mod._upsert_camera_in_suite_config(
        "cam_07",
        "rtsp://192.168.1.77:554/user=admin&password=&channel=1&stream=0.sdp",
        arp_reader=fake_arp,
        port_checker=lambda ip, port: (probed.append((ip, port)) or True),
    )
    assert probed == [("192.168.1.77", 554)]
    assert entry["mac"] == "c8:22:02:99:aa:bb"
    saved2 = json.loads(cfg_file.read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in saved2["cameras"]}
    assert "cam_07" in by_name
    assert by_name["cam_07"]["ip"] == "192.168.1.77"
    assert by_name["cam_07"]["mac"] == "c8:22:02:99:aa:bb"
    assert "192.168.1.77:554" in by_name["cam_07"]["main_rtsp"]


def test_ip_mitigation_slice2_dedicated_nvr_unit_tracking(tmp_path):
    """Slice 2 (Bug #3): verify dedicated NVR unit MAC->IP drift recovery via management port 34567 (554 closed)."""
    import importlib.util
    import json

    srv_path = Path(__file__).resolve().parent.parent / "nvr-web" / "server.py"
    spec = importlib.util.spec_from_file_location("nvr_web_server_s2", srv_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cfg_file = tmp_path / "nvr_config.json"
    cfg_file.write_text(json.dumps({"sppg_id": "DEMO0003", "kitchen_name": "Demo Site C", "cameras": []}), encoding="utf-8")

    mod.CONFIG_FILE = cfg_file
    mod.SETTINGS_FILE = tmp_path / "settings.json"
    mod.RECONCILE_LOG_FILE = tmp_path / "reconcile.json"
    mod._RECONCILE_LAST_BY_CAM.clear()
    mod.save_settings({"reconcile_enabled": True})

    # Register dedicated Xihancam NVR unit with auto-MAC resolution
    unit = mod._upsert_nvr_unit_in_suite_config(
        "nvr_xihancam_1",
        "192.168.1.2",
        ports=[34567, 80],
        arp_reader=lambda: {"c8:22:02:8d:cb:7f": "192.168.1.2"},
        port_checker=lambda ip, port: True,
    )
    assert unit["mac"] == "c8:22:02:8d:cb:7f"

    # Simulate DHCP move .2 -> .34 where only port 34567 is open (554 closed)
    res = mod.reconcile_camera_ips_by_mac(
        force=True,
        arp_reader=lambda: {"c8:22:02:8d:cb:7f": "192.168.1.34"},
        arp_sweeper=lambda p: None,
        port_checker=lambda ip, port: (ip == "192.168.1.34" and port == 34567),
        mtx_requester=lambda m, p, d=None: (200, {"items": []}),
    )
    assert res["ok"] is True
    assert res["nvr_units_checked"] == 1
    assert res["updated_count"] == 1
    assert res["updated"][0]["device_type"] == "nvr_unit"
    assert res["updated"][0]["old_ip"] == "192.168.1.2"
    assert res["updated"][0]["new_ip"] == "192.168.1.34"

    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved["nvr_units"][0]["ip"] == "192.168.1.34"
    evts = mod.load_reconcile_events()
    assert len(evts) == 1 and evts[0]["device_type"] == "nvr_unit"


def test_always_record_main_cameras_guardrail(tmp_path):
    """Verify save_camera_to_yml & apply_camera_priorities always enforce record: yes on main cameras while keeping *_sub record: no."""
    import importlib.util

    srv_path = Path(__file__).resolve().parent.parent / "nvr-web" / "server.py"
    spec = importlib.util.spec_from_file_location("nvr_web_server_rec", srv_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    yml_file = tmp_path / "mediamtx.generated.yml"
    yml_file.write_text(
        "paths:\n"
        "  cam_01:\n"
        "    record: no\n"
        "    runOnInit: ffmpeg -i rtsp://192.168.1.3:554/stream0\n"
        "  cam_01_sub:\n"
        "    record: no\n"
        "    runOnDemand: ffmpeg -i rtsp://192.168.1.3:554/stream1\n",
        encoding="utf-8",
    )
    mod.MEDIAMTX_YML = yml_file

    # 1. save_camera_to_yml must enforce record: yes for both priority=True and priority=False
    mod.save_camera_to_yml("cam_02", "rtsp://192.168.1.6:554/stream0", priority=False)
    txt1 = yml_file.read_text(encoding="utf-8")
    assert "  cam_02:\n    record: yes\n" in txt1

    # 2. apply_camera_priorities must overwrite stale record: no on cam_01 while keeping cam_01_sub record: no
    mod.mtx_request = lambda m, p, d=None: (
        200,
        {
            "items": [
                {"name": "cam_01", "runOnInit": "ffmpeg -i rtsp://192.168.1.3:554/stream0"},
                {"name": "cam_01_sub", "runOnDemand": "ffmpeg -i rtsp://192.168.1.3:554/stream1"},
                {"name": "cam_02", "runOnDemand": "ffmpeg -i rtsp://192.168.1.6:554/stream0"},
            ]
        },
    )
    ok, _, prio = mod.apply_camera_priorities(["cam_01"])
    assert ok is True and prio == ["cam_01"]
    txt2 = yml_file.read_text(encoding="utf-8")
    assert "  cam_01:\n    record: yes\n" in txt2
    assert "  cam_02:\n    record: yes\n" in txt2
    assert "  cam_01_sub:\n    record: no\n" in txt2


def test_generate_mediamtx_yml_default_record_profile_sub_and_always_record():
    """Slice 1 (Lapis 1): Default record_profile='sub' with safe fallback to main_url and record: yes on all main cams."""
    cams = [
        {
            "name": "cam_01",
            "brand": "Hikvision",
            "main_url": "rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/101",
            "sub_url": "rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/102",
            "priority": True,
        },
        {
            "name": "cam_02",
            "brand": "Dahua",
            "main_url": "rtsp://admin:pass@192.168.1.51:554/cam/realmonitor?channel=1&subtype=0",
            "sub_url": None,
            "priority": False,
        },
        {
            "name": "cam_03",
            "brand": "V380 Pro",
            "main_url": "rtsp://192.168.1.133:554/live/ch00_0",
            "sub_url": "rtsp://192.168.1.133:554/live/ch00_1",
            "priority": False,
        },
    ]
    yml_default = generate_mediamtx_yml(cams, "/mnt/data/rekaman_cctv")
    # Default uses sub_url when available, falls back to main_url when sub_url is None
    assert "  cam_01:\n    source: rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/102\n    rtspTransport: tcp\n    sourceOnDemand: no\n    record: yes" in yml_default
    assert "  cam_02:\n    source: rtsp://admin:pass@192.168.1.51:554/cam/realmonitor?channel=1&subtype=0\n    rtspTransport: tcp\n    sourceOnDemand: yes\n" in yml_default
    assert "-i rtsp://192.168.1.133:554/live/ch00_1 -c:v copy" in yml_default
    assert "  cam_01_sub:\n    record: no\n" in yml_default
    assert "  cam_03_sub:\n    record: no\n" in yml_default

    # Explicit record_profile="main" still selects main_url
    yml_main = generate_mediamtx_yml(cams, "/mnt/data/rekaman_cctv", record_profile="main")
    assert "  cam_01:\n    source: rtsp://admin:pass@192.168.1.50:554/Streaming/Channels/101\n" in yml_main


def test_archive_compress_old_recordings_pass_atomic_and_safe(tmp_path: Path):
    """Slice 2 (Lapis 2): Background H.264 +faststart archiver (skip fresh/.arch.mp4, atomic replace, safe rollback)."""
    import importlib.util
    import os
    from types import SimpleNamespace

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_arch", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rec_root = tmp_path / "rekaman"
    cam_dir = rec_root / "cam_01"
    cam_dir.mkdir(parents=True)

    now = 1_700_000_000.0
    old_mtime = now - (30 * 3600)    # 30h old (> 24h)
    fresh_mtime = now - (2 * 3600)   # 2h old (< 24h)

    # 1. Old eligible file (> 1MB), already-archived file, fresh file, and newest active file
    old_raw = cam_dir / "2026-12-19_10-00-00.mp4"
    old_raw.write_bytes(b"x" * 1_500_000)
    os.utime(old_raw, (old_mtime, old_mtime))

    already_arch = cam_dir / "2026-12-19_09-00-00.arch.mp4"
    already_arch.write_bytes(b"a" * 1_200_000)
    os.utime(already_arch, (old_mtime - 3600, old_mtime - 3600))

    fresh_raw = cam_dir / "2026-12-20_10-00-00.mp4"
    fresh_raw.write_bytes(b"f" * 1_500_000)
    os.utime(fresh_raw, (fresh_mtime, fresh_mtime))

    newest_active = cam_dir / "2026-12-20_12-00-00.mp4"
    newest_active.write_bytes(b"n" * 1_500_000)
    os.utime(newest_active, (now - 10, now - 10))

    seen_cmds: list[list[str]] = []

    def fake_ffmpeg_ok(cmd, **kwargs):
        seen_cmds.append(cmd)
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"z" * 400_000)  # smaller than 1.5MB
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res_ok = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ffmpeg_ok, loadavg_fn=lambda: (0.2, 0.2, 0.2)
    )
    assert res_ok["compressed"] == 1
    assert res_ok["failed"] == 0
    assert res_ok["bytes_saved"] == 1_100_000
    assert len(seen_cmds) == 1
    cmd0 = seen_cmds[0]
    assert "nice" in cmd0 and "19" in cmd0
    assert "libx264" in cmd0 and "+faststart" in cmd0 and "-threads" in cmd0
    assert not old_raw.exists()
    final_arch = cam_dir / "2026-12-19_10-00-00.arch.mp4"
    assert final_arch.exists()
    assert abs(final_arch.stat().st_mtime - old_mtime) < 2.0
    assert already_arch.exists() and fresh_raw.exists() and newest_active.exists()

    # 2. Safe rollback when ffmpeg fails: original preserved, .arch.tmp.mp4 removed
    old_fail = cam_dir / "2026-12-19_11-00-00.mp4"
    old_fail.write_bytes(b"y" * 1_500_000)
    os.utime(old_fail, (old_mtime + 60, old_mtime + 60))

    def fake_ffmpeg_fail(cmd, **kwargs):
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"partial")
        return SimpleNamespace(returncode=1, stdout="", stderr="encode error")

    res_fail = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ffmpeg_fail, loadavg_fn=lambda: (0.2, 0.2, 0.2)
    )
    assert res_fail["compressed"] == 0 and res_fail["failed"] == 1
    assert old_fail.exists()
    assert not (cam_dir / "2026-12-19_11-00-00.arch.tmp.mp4").exists()
    assert not (cam_dir / "2026-12-19_11-00-00.arch.mp4").exists()


def test_archive_compress_adaptive_grades_cpu_guard_and_orphan_cleanup(tmp_path: Path):
    """Slice 1 (30d Cloud Plan): CPU Load Guard, Priority Gate, Adaptive Grades 1/2/3, Clock Drift, Orphan Cleanup."""
    import importlib.util
    import os
    from types import SimpleNamespace

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_arch_s1", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rec_root = tmp_path / "rekaman"
    cam_dir = rec_root / "cam_01"
    cam_dir.mkdir(parents=True)

    now = 1_700_000_000.0
    old_mtime = now - (30 * 3600)

    # Orphan temp file + real files
    orphan = cam_dir / "crashed.arch.tmp.mp4"
    orphan.write_bytes(b"0" * 5000)
    assert mod.cleanup_orphan_archive_temps(rec_root) == 1
    assert not orphan.exists()

    # Future clock-drift file + newest active file + 3 old eligible files
    drift = cam_dir / "2026-12-25_00-00-00.mp4"
    drift.write_bytes(b"d" * 1_500_000)
    os.utime(drift, (now + 7200, now + 7200))

    active = cam_dir / "2026-12-20_12-00-00.mp4"
    active.write_bytes(b"n" * 1_500_000)
    os.utime(active, (now - 10, now - 10))

    f1 = cam_dir / "2026-12-19_01-00-00.mp4"
    f2 = cam_dir / "2026-12-19_02-00-00.mp4"
    f3 = cam_dir / "2026-12-19_03-00-00.mp4"
    for idx, fp in enumerate((f1, f2, f3)):
        fp.write_bytes(b"x" * 1_500_000)
        os.utime(fp, (old_mtime + idx * 60, old_mtime + idx * 60))

    cmds: list[list[str]] = []

    def fake_ok(cmd, **kwargs):
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"z" * 300_000)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    # 1. CPU Load Guard skips pass
    r_cpu = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ok, loadavg_fn=lambda: (2.4, 1.8, 1.5)
    )
    assert r_cpu["skipped_reason"] == "high_cpu_load" and len(cmds) == 0

    # 2. Head-of-Line Priority Gate skips pass when disk >= 80%
    r_disk = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ok, disk_used_pct=82.0, loadavg_fn=lambda: (0.3, 0.3, 0.3)
    )
    assert r_disk["skipped_reason"] == "disk_high_priority_cleanup" and len(cmds) == 0

    # 3. Adaptive Grade 1 (<70%), Grade 2 (70-85%), Grade 3 (>85%)
    r1 = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ok, cloud_used_pct=40.0, loadavg_fn=lambda: (0.2, 0.2, 0.2)
    )
    assert r1["grade"] == "grade1" and r1["compressed"] == 1
    assert "scale='min(960,iw)':-2" in cmds[-1] and "28" in cmds[-1]

    r2 = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ok, cloud_used_pct=75.0, loadavg_fn=lambda: (0.2, 0.2, 0.2)
    )
    assert r2["grade"] == "grade2" and r2["compressed"] == 1
    assert "scale='min(640,iw)':-2" in cmds[-1] and "32" in cmds[-1]

    r3 = mod.compress_old_recordings_pass(
        rec_dir=rec_root, now_ts=now, runner=fake_ok, cloud_used_pct=90.0, loadavg_fn=lambda: (0.2, 0.2, 0.2)
    )
    assert r3["grade"] == "grade3" and r3["compressed"] == 1
    assert "scale='min(480,iw)':-2" in cmds[-1] and "35" in cmds[-1]

    # 4. Clock drift file was never compressed
    assert drift.exists()


def test_cloud_offload_pass_throttled_eviction_fifo_and_failsafe(tmp_path: Path):
    """Slice 2 (30d Cloud Plan): rclone throttled upload, incremental index, Two-Phase Eviction, FIFO --drive-use-trash=false."""
    import importlib.util
    import json
    import os
    from types import SimpleNamespace

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_cloud_s2", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rec_root = tmp_path / "rekaman"
    cam_dir = rec_root / "cam_01"
    cam_dir.mkdir(parents=True)
    idx_file = tmp_path / "cloud_index.json"

    f_arch = cam_dir / "2026-12-19_08-00-00.arch.mp4"
    f_arch.write_bytes(b"a" * 200_000)
    os.utime(f_arch, (1_699_900_000, 1_699_900_000))
    f_unindexed = cam_dir / "2026-12-19_09-00-00.arch.mp4"
    f_unindexed.write_bytes(b"b" * 200_000)
    os.utime(f_unindexed, (1_699_950_000, 1_699_950_000))

    cfg = {
        "enabled": True,
        "rclone_remote": "gdrive_shared",
        "remote_root": "BGN-NVR-Archive",
        "bwlimit_schedule": "06:00,128K 22:00,512K",
        "cloud_quota_gb": 10.0,
        "eviction_trigger_pct": 75.0,
        "max_upload_gb_per_day": 15.0,
        "index_sync_interval_sec": 21600,
        "timeout_sec": 240,
    }

    # 1. Fail-safe no-op when rclone not installed
    r_no_bin = mod.cloud_offload_pass(
        rec_dir=rec_root, rclone_bin="", index_path=idx_file, cfg_override=cfg
    )
    assert r_no_bin["skipped_reason"] == "rclone_not_installed"

    # 2. Pause upload when active cloud playback stream is running
    mod._CLOUD_ACTIVE_STREAMS = 1
    r_busy = mod.cloud_offload_pass(
        rec_dir=rec_root, rclone_bin="/usr/bin/rclone", index_path=idx_file, cfg_override=cfg
    )
    assert r_busy["skipped_reason"] == "active_cloud_playback"
    mod._CLOUD_ACTIVE_STREAMS = 0

    # 3. Throttled upload + incremental cloud_index.json
    seen_cmds: list[list[str]] = []

    def fake_rclone(cmd, **kwargs):
        seen_cmds.append(cmd)
        if "lsjson" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"ID": "drive_id_001"}]), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    r_up = mod.cloud_offload_pass(
        rec_dir=rec_root,
        disk_used_pct=50.0,
        now_ts=1_700_000_000.0,
        runner=fake_rclone,
        rclone_bin="/usr/bin/rclone",
        index_path=idx_file,
        cfg_override=cfg,
    )
    assert r_up["uploaded"] == 1 and r_up["evicted"] == 0
    copy_cmds = [c for c in seen_cmds if "copy" in c]
    assert len(copy_cmds) == 1
    assert "--bwlimit" in copy_cmds[0] and "--transfers" in copy_cmds[0]
    idx_data = mod.load_cloud_index(idx_file)
    assert "cam_01/2026-12-19_08-00-00.arch.mp4" in idx_data["items"]
    assert idx_data["items"]["cam_01/2026-12-19_08-00-00.arch.mp4"]["id"] == "drive_id_001"
    assert f_arch.exists()  # Disk 50% < 75%, not evicted yet

    # 4. Two-Phase Safe Eviction at disk 76%: evicts ONLY indexed file, preserves unindexed file
    r_ev = mod.cloud_offload_pass(
        rec_dir=rec_root,
        disk_used_pct=76.0,
        now_ts=1_700_000_060.0,
        runner=fake_rclone,
        rclone_bin="/usr/bin/rclone",
        index_path=idx_file,
        cfg_override=cfg,
    )
    assert r_ev["evicted"] == 1
    assert not f_arch.exists()
    assert f_unindexed.exists()

    # 5. Per-Dapur Cloud Quota FIFO uses --drive-use-trash=false when > 95%
    idx_data = mod.load_cloud_index(idx_file)
    idx_data["items"]["cam_01/2026-12-19_08-00-00.arch.mp4"]["size"] = int(10 * (1024 ** 3))
    mod.save_cloud_index(idx_data, idx_file)
    seen_cmds.clear()
    r_fifo = mod.cloud_offload_pass(
        rec_dir=rec_root,
        disk_used_pct=50.0,
        now_ts=1_700_000_120.0,
        runner=fake_rclone,
        rclone_bin="/usr/bin/rclone",
        index_path=idx_file,
        cfg_override=cfg,
    )
    assert r_fifo["fifo_deleted"] == 1
    del_cmds = [c for c in seen_cmds if "deletefile" in c]
    assert len(del_cmds) == 1 and "--drive-use-trash=false" in del_cmds[0]


def test_cloud_range_proxy_unified_listing_and_anti_idor(tmp_path: Path):
    """Slice 3 (30d Cloud Plan): Unified list_recordings dedup + tier_tag, anti-IDOR whitelist, 2MB bounded Range."""
    import importlib.util

    srv_path = Path("/home/rsakti/bgn-nvr-suite/nvr-web/server.py")
    spec = importlib.util.spec_from_file_location("nvr_web_server_cloud_s3", srv_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rec_root = tmp_path / "rekaman"
    cam_dir = rec_root / "cam_01"
    cam_dir.mkdir(parents=True)
    idx_file = tmp_path / "cloud_index.json"

    # Local HD + Local Arsip (also in cloud_index -> must dedup to local)
    (cam_dir / "2026-12-20_10-00-00.mp4").write_bytes(b"h" * 100_000)
    (cam_dir / "2026-12-19_10-00-00.arch.mp4").write_bytes(b"a" * 80_000)

    mod.save_cloud_index(
        {
            "items": {
                "cam_01/2026-12-19_10-00-00.arch.mp4": {
                    "id": "drive_dup_01",
                    "cam": "cam_01",
                    "name": "2026-12-19_10-00-00.arch.mp4",
                    "size": 80_000,
                    "mtime": 1_700_000_000.0,
                },
                "cam_01/2026-12-10_08-00-00.arch.mp4": {
                    "id": "drive_cloud_only_02",
                    "cam": "cam_01",
                    "name": "2026-12-10_08-00-00.arch.mp4",
                    "size": 10_000_000,
                    "mtime": 1_699_000_000.0,
                },
            }
        },
        idx_file,
    )
    mod.get_all_recording_roots = lambda: [rec_root]

    items = mod.list_recordings(index_path=idx_file)
    by_name = {i["filename"]: i for i in items}
    assert len(items) == 3
    assert by_name["2026-12-20_10-00-00.mp4"]["tier_tag"] == "hd"
    assert by_name["2026-12-19_10-00-00.arch.mp4"]["tier_tag"] == "arsip"
    assert by_name["2026-12-19_10-00-00.arch.mp4"]["url"].startswith("/recordings/")
    assert by_name["2026-12-10_08-00-00.arch.mp4"]["tier_tag"] == "cloud"
    assert by_name["2026-12-10_08-00-00.arch.mp4"]["url"] == "/api/recordings/cloud/drive_cloud_only_02"

    # Anti-IDOR whitelist & Seamless Fallback
    assert mod.resolve_cloud_file_by_id("drive_cloud_only_02", idx_file) is not None
    assert mod.resolve_cloud_file_by_id("foreign_kitchen_id_999", idx_file) is None
    assert mod.resolve_cloud_file_by_rel("cam_01/2026-12-10_08-00-00.arch.mp4", idx_file)["id"] == "drive_cloud_only_02"

    # Bounded 2MB HTTP Range calculation (Re-Check #7)
    assert mod.compute_bounded_byte_range("bytes=0-", 10_000_000, 2_097_152) == (0, 2_097_151)
    assert mod.compute_bounded_byte_range("bytes=5000000-", 10_000_000, 2_097_152) == (5_000_000, 7_097_151)
    assert mod.compute_bounded_byte_range("bytes=9500000-", 10_000_000, 2_097_152) == (9_500_000, 9_999_999)
    assert mod.compute_bounded_byte_range("bytes=99999999-", 10_000_000, 2_097_152) is None

    # Shared cloud_summary helper for /api/status and /api/recordings
    summary = mod._build_cloud_summary(index_path=idx_file)
    for k in ("enabled", "used_gb", "quota_gb", "used_pct", "active_grade", "auth_ok"):
        assert k in summary


def test_migrate_rbac_tier2_idempotent_and_preserves_admin_password(tmp_path: Path):
    """Slice 1 (RBAC Tier Migration): create Tier 1 superadmin, downgrade admin -> kasppg (Tier 2) without changing password."""
    import json
    from scripts.migrate_rbac_tier2 import migrate_users_file

    uf = tmp_path / "users.json"
    orig_hash = "scrypt$00112233445566778899aabbccddeeff$deadbeef"
    uf.write_text(
        json.dumps(
            {
                "version": 1,
                "users": {
                    "admin": {
                        "username": "admin",
                        "role": "mitra",
                        "password_hash": orig_hash,
                        "active": True,
                        "allowed_cameras": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    r1 = migrate_users_file(uf, "sysadmin", "SuperAman2026!")
    assert r1["ok"] is True and r1["created_super"] is True and r1["downgraded_admin"] is True
    assert (tmp_path / "users.json.bak").exists()
    data = json.loads(uf.read_text(encoding="utf-8"))
    assert data["users"]["sysadmin"]["role"] == "teknisi"
    assert data["users"]["sysadmin"]["password_hash"].startswith("scrypt$")
    assert data["users"]["admin"]["role"] == "kasppg"
    assert data["users"]["admin"]["password_hash"] == orig_hash

    # Idempotent second run: no duplicate, no overwrite
    r2 = migrate_users_file(uf, "sysadmin", "DifferentPass999!")
    assert r2["created_super"] is False and r2["downgraded_admin"] is False
    data2 = json.loads(uf.read_text(encoding="utf-8"))
    assert data2["users"]["sysadmin"]["password_hash"] == data["users"]["sysadmin"]["password_hash"]


def test_anti_oom_and_log_hardening_script_and_vm_provisioner():
    """Verify permanent Anti-OOM, kernel.panic=10, swap, rsyslog disable & MemoryMax script and vm_provisioner integration."""
    import subprocess

    script_path = (Path(__file__).resolve().parent.parent / "scripts/harden_anti_oom_log.sh")
    assert script_path.exists()
    subprocess.check_call(["bash", "-n", str(script_path)])
    s_txt = script_path.read_text(encoding="utf-8")
    for token in (
        "kernel.panic = 10",
        "vm.panic_on_oom = 0",
        "SystemMaxUse=100M",
        "rsyslog",
        "MemoryMax=",
        "swapfile_bgn",
        "bgn-zram-swap",
    ):
        assert token in s_txt, f"Missing {token} in harden_anti_oom_log.sh"

    vp_txt = (Path(__file__).resolve().parent.parent / "wizard/vm_provisioner.py").read_text(encoding="utf-8")
    assert "kernel.panic = 10" in vp_txt
    assert "vm.panic_on_oom = 0" in vp_txt


def test_ux_rec_cam_scroll_and_live_card_inline_rename():
    """Verify Tab Rekaman horizontal scroll fix (cam 7+) and inline camera rename on Live View cards (Tier 1 & kasppg)."""
    html = (Path(__file__).resolve().parent.parent / "nvr-web/index.html").read_text(encoding="utf-8")
    assert ".h-scroll {" in html and "min-width: 0;" in html
    assert "scrollStrip('rec-cam-pills', -240)" in html
    assert "scrollStrip('rec-cam-pills', 240)" in html
    assert "scrollStrip('rec-date-pills', -240)" in html
    assert "scrollStrip('rec-date-pills', 240)" in html
    assert "function canRenameCamera()" in html
    snap_part = html.split("function _buildSnapCardHtml", 1)[1].split("function _buildLiveCardHtml", 1)[0]
    live_part = html.split("function _buildLiveCardHtml", 1)[1].split("function renderCameras", 1)[0]
    assert "renameCameraLabel(" in snap_part
    assert "renameCameraLabel(" in live_part

    srv = (Path(__file__).resolve().parent.parent / "nvr-web/server.py").read_text(encoding="utf-8")
    lbl_block = srv.split('if self.path == "/api/cameras/label":', 1)[1][:350]
    assert '"cameras:manage"' in lbl_block and '"kasppg"' in lbl_block


def test_slice_a_p0_trust_killers_favicon_branding_login_and_rtsp_guard():
    """Slice A (P0 Trust Killers): brand favicon 200, custom error page, version_string, title inject, login eye+spinner, WAN :8090 & empty RTSP guard."""
    srv = (Path(__file__).resolve().parent.parent / "nvr-web/server.py").read_text(encoding="utf-8")
    assert "def version_string(self):" in srv
    assert "def send_error(self," in srv
    assert '"/favicon.ico", "/favicon.svg"' in srv
    assert "<title>{kname} — NVR</title>" in srv

    html = (Path(__file__).resolve().parent.parent / "nvr-web/index.html").read_text(encoding="utf-8")
    assert 'href="/favicon.svg"' in html
    assert "function toggleLoginPass()" in html
    assert "Memeriksa..." in html
    assert "isLanHost" in html
    assert html.count("c.rtsp_local ?") >= 2


def test_slice_b_p1_enterprise_polish_no_native_popups_and_honest_30d():
    """Slice B (P1 Enterprise Polish): 0 native alert/confirm/prompt, custom modal, honest 30d Cloud retention, reconnect btn."""
    import re

    html = (Path(__file__).resolve().parent.parent / "nvr-web/index.html").read_text(encoding="utf-8")
    native_popups = re.findall(r"\b(alert|confirm|prompt)\s*\(", html)
    assert native_popups == [], f"Found remaining native browser popups: {native_popups}"
    assert 'id="ui-dialog-modal"' in html
    assert "function uiConfirm(" in html
    assert "function uiPrompt(" in html
    assert "☁️ 30 hr" in html
    assert "↻ Coba Sambungkan" in html
    non_comment_lines = [l for l in html.splitlines() if not l.strip().startswith("//")]
    assert not any("policy_state.json" in l for l in non_comment_lines), "policy_state.json leaked into UI text"
