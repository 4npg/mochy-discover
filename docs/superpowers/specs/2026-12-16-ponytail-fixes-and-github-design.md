# Mochy Discover — Ponytail Fixes & Public GitHub Publish Design

- **Ngày:** 2026-12-16
- **Kích thước:** Dự án nhỏ nhiều tệp (fixes + public repo packaging)
- **Repo mục tiêu:** `https://github.com/4npg/mochy-discover` (Public)

---

## 1. Mục tiêu & Lý do (Intent & Why)
1. Khắc phục các lỗi hành vi thật và cạnh biên nhỏ đã phát hiện trong bài review Ponytail (`1–6`, `8–9`, cộng phần dùng chung `load_managed_playlists` ở `7`) mà không xáo trộn phần engine retrieval/API đang ổn định.
2. Đóng gói lại repo sạch sẽ, chuẩn tài liệu cho người dùng bên ngoài clone cài đặt trên Windows, tạo repo **Public** `4npg/mochy-discover` và push nhánh `main`.

## 2. Các hướng đã cân nhắc (Approaches)
1. **Hướng 1 — Sửa trọn lỗi hành vi thật (`1–6`, `8–9` + `load_managed_playlists`), chuẩn hóa `README`/`LICENSE`/`pyproject.toml`, giữ nguyên lịch sử git rồi push Public *(Đã chọn)***: Diff nhỏ gọn, sửa dứt điểm các lỗi thực tế và giữ nguyên lịch sử commit rõ ràng; đã quét lịch sử git và xác nhận không chứa token/bí mật.
2. **Hướng 2 — Hướng 1 + refactor lớn `retrieval.py` / `innertube.py` / `ranker.py`** — loại vì chạm sâu 4 file lớn, tăng rủi ro hồi quy không cần thiết trước khi public.
3. **Hướng 3 — Lọc/xóa lịch sử commit & `docs/superpowers/` trước khi push Public** — loại vì người dùng chọn giữ lịch sử và tài liệu kiến trúc hiện có.

## 3. Thiết kế chi tiết

### 3.1 Sửa lỗi Ponytail (Code & Tests)
1. **Smart Radio tôn trọng `cfg.blocked_artists` và `cfg.exclude_keywords`** (`src/mochy_discover/engine/ranker.py`, `src/mochy_discover/engine/pipeline.py`, `tests/test_retrieval_and_ranker.py`):
   - Cập nhật `assemble_smart_radio(ranked, seed, taste, library, cfg, existing_queue_ids, count=15)` nhận `cfg: AppConfig`.
   - Gộp `cfg.blocked_artists` vào `blocked` tương tự `assemble_daily_playlists` (qua 1 helper chung `_combined_blocked(taste, cfg)`) và dùng `cfg.exclude_keywords` thay cho `DEFAULT_EXCLUDE_KEYWORDS` khi lấy fallback từ `library.songs`.
   - Cập nhật caller tại `pipeline.py` và các test ở `tests/test_retrieval_and_ranker.py`, bổ sung test chứng minh Smart Radio loại trừ nghệ sĩ trong `cfg.blocked_artists` và keyword tùy chỉnh trong `cfg.exclude_keywords`.

2. **Tải playlist dùng chung, fallback `Library.json` khi `staged` chỉ có một phần, và an toàn `[p]` Play** (`src/mochy_discover/engine/pipeline.py`, `src/mochy_discover/cli.py`, `src/mochy_discover/tui.py`, `tests/test_pipeline_and_scheduler.py`, `tests/test_cli_and_tui.py`):
   - Tách helper đọc playlist dùng chung (không tạo mới `state.db` nếu chưa tồn tại):
     - Cho danh sách tổng quan (`explain`, `load_tui_state`): ưu tiên `staged_playlists` nếu khác rỗng; chỉ fallback sang `Library.json` khi `staged_playlists` rỗng (không làm sống lại playlist cũ đã rút khỏi đợt refresh mới nhất).
     - Cho `run_play_playlist(data_dir, target, replace=False)`: tìm `playlist_id` trong `staged_playlists` trước; nếu `selected is None`, tiếp tục fallback sang `Library.json` cho đúng `playlist_id` đó (ngay cả khi `staged_playlists` chứa playlist khác).
   - Bổ sung `OSError` và `sqlite3.Error` vào `except` của `[p]` Play trong `tui.py` và các handler `_cmd_play` / `_cmd_radio` / `_cmd_explain` trong `cli.py`.

3. **Không tạo `state.db` / file WAL ở các lệnh chỉ đọc** (`src/mochy_discover/db.py` hoặc read-only helper, `src/mochy_discover/cli.py`, `src/mochy_discover/tui.py`, `tests/test_cli_and_tui.py`):
   - Khi `db_path` chưa tồn tại, `_cmd_status`, `_load_explain_playlists`, `run_play_playlist` (nếu fallback Library), và `load_tui_state` trả về dữ liệu rỗng mặc định (`staged=[]`, `arms=[]`, `pending_staged=False`, `last_refresh=None`, `novelty_count=0`, `injected_count=0`) mà **không** mở `StateStore(db_path)` ghi DDL/WAL lên đĩa.
   - Khi `db_path` đã tồn tại, mở bằng SQLite URI `?mode=ro` để đọc an toàn không tạo file/WAL mới nếu chưa bật (bắt `sqlite3.Error` về mặc định nếu DB trống/hỏng).

4. **Xả bộ đệm phím Windows sau tác vụ TUI chạy lâu** (`src/mochy_discover/tui.py`, `tests/test_cli_and_tui.py`):
   - Thêm helper `_flush_pending_keys()`: trên `win32` xả hết `msvcrt.kbhit()` bằng `msvcrt.getwch()` trước khi đọc phím tiếp theo sau các nhánh `[r]`, `[a]`, `[p]`, `[m]`.

5. **Sửa cắt chữ rộng CJK trong `_wrap_cell`** (`src/mochy_discover/tui.py`, `tests/test_cli_and_tui.py`):
   - Dùng `rich.cells.chop_cells(word, line_width)` để lấy đoạn đầu vừa `line_width` rồi cắt phần còn lại theo đúng số ký tự của đoạn đó (`len(chunk)` trước khi padding), đảm bảo không rơi mất ký tự khi chiều rộng cột là số lẻ (ví dụ `line_width=37`).

6. **Ngưỡng tỷ trọng tối thiểu cho tên cụm `"V-Pop & Indie"` / `"V-Pop & R&B"`** (`src/mochy_discover/engine/taste.py`, `tests/test_taste_and_clustering.py`):
   - Chỉ gắn nhãn `"V-Pop & Indie"` khi `raw.raw_weight > 0` và `genre_weights.get("alternative", 0.0) / raw.raw_weight >= 0.15`; tương tự `"V-Pop & R&B"` khi `genre_weights.get("r&b", 0.0) / raw.raw_weight >= 0.15`; ngược lại giữ `"V-Pop"`.

7. **Hoàn thiện script cài global CLI & test shebang khoảng trắng** (`scripts/install-global.ps1`, `tests/test_global_launcher.py`):
   - Trong `scripts/install-global.ps1`: chạy `[Environment]::ExpandEnvironmentVariables(...)` cho từng mục `USER_PATH` trước `Normalize-DirPath`, và ở nhánh fallback `*Python*\Scripts` chỉ chấp nhận thư mục có file anh em `python.exe` ở thư mục cha.
   - Trong `tests/test_global_launcher.py`: chấp nhận cả shebang có ngoặc kép `#!"..."` bên cạnh `#!...`.

### 3.2 Chuẩn bị & Đẩy lên GitHub Public (`4npg/mochy-discover`)
1. **Thêm `LICENSE`:** MIT License (Copyright 2026 `4npg`).
2. **Cập nhật `pyproject.toml`:** thêm `license = "MIT"`, `authors = [{ name = "4npg" }]`, và `[project.urls]` (`Homepage`, `Repository`, `Issues` trỏ `https://github.com/4npg/mochy-discover`).
3. **Tổng quát hóa `README.md`:** bỏ toàn bộ đường dẫn cứng `C:\Users\Admin\mochy-discover`; hướng dẫn đủ quy trình cho người dùng mới (`git clone`, tạo `.venv`, `pip install -e .`, `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1`, bật `Settings -> Integrations -> Local MCP server -> Allow AI control` trong Mochy Desktop, danh sách lệnh CLI/TUI, và chạy test `pytest`).
4. **Kiểm tra an toàn & Publish Public:** xác nhận toàn bộ test `pytest -v -W error::RuntimeWarning` xanh và `git status` sạch, rồi chạy `gh repo create mochy-discover --public --description "Spotify-style local music discovery engine, CLI, and ASCII TUI for Mochy Desktop" --source=. --remote=origin --push` và xác minh remote URL + nhánh `main` trên GitHub.

## 4. Ràng buộc & Ngoài phạm vi
- **Không** refactor `retrieval.py` (radio vs cluster) hay `clients/innertube.py` (`_cached_post`), giữ nguyên `docs/superpowers/` và lịch sử commit hiện có.
- Không chạm vào `C:\Users\Admin\AppData\Roaming\Mochy\Library.json` hay Task Scheduler khi test và verify.
- Phần để lại cho bước lập kế hoạch: tách hàm helper read-only DB/SQLite và danh sách test TDD cụ thể cho từng mục sửa.
