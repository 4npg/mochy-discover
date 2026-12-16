# Mochy Discover — Global CLI Launcher Design

- **Ngày:** 2026-12-16
- **Kích thước thay đổi:** Thay đổi nhỏ (Small change)
- **Repo:** `C:\Users\Admin\mochy-discover`

---

## 1. Mục tiêu & Lý do (Intent & Why)
- Cho phép gọi `mochy-discover` (cùng toàn bộ subcommand như `status`, `refresh`, `apply`, `radio`, `play`, `explain`, `config`, `schedule` và giao diện TUI mặc định) từ **bất kỳ thư mục nào** trên PowerShell, CMD, Windows Terminal, `Win+R` hoặc terminal trong Antigravity CLI, không cần tìm hay `cd` vào `C:\Users\Admin\mochy-discover`.

## 2. Mục tiêu, Không mục tiêu & Ràng buộc
- **Mục tiêu:**
  - Lệnh `mochy-discover` chạy được ngay từ mọi thư mục làm việc mà không cần mở lại cửa sổ terminal mới.
  - Giữ nguyên `.venv` cô lập tại `C:\Users\Admin\mochy-discover\.venv`; chỉnh sửa mã nguồn trong `src/` có hiệu lực tức thì (editable install).
  - `mochy-discover schedule install` vẫn tự động phân giải đúng `C:\Users\Admin\mochy-discover\.venv\Scripts\pythonw.exe`.
  - Có cơ chế cài đặt / gỡ cài đặt lặp lại được và được kiểm chứng bằng `pytest`.
- **Không mục tiêu (Non-goals):**
  - Không tạo Antigravity plugin hoặc slash command `/mochy-discover:...` (người dùng đã chọn phạm vi terminal toàn cục).
  - Không cài `httpx`, `rich`, `tomli-w` vào Python 3.14 toàn cục.
  - Không sửa Windows Registry `PATH` hay PowerShell `$PROFILE`.
- **Tránh (Anti-goals):**
  - Không thêm thẳng `.venv\Scripts` vào `PATH` (tránh đè `python`, `pip`, `pytest` toàn cục).
  - Không dùng `.cmd` shim nếu có thể dùng bản sao native launcher `.exe` của pip/distlib, để tránh nhắc `"Terminate batch job (Y/N)?"` khi nhấn Ctrl+C và giữ nguyên xử lý console TUI/exit code.

## 3. Các hướng đã cân nhắc (Approaches)
1. **Đặt native launcher `.exe` trong `Python314\Scripts` (có sẵn trong `USER_PATH`) trỏ về `.venv` cô lập *(Đã chọn)***
   - Dùng trực tiếp `C:\Users\Admin\AppData\Local\Programs\Python\Python314\Scripts` (đã nằm sẵn trong Windows User `PATH` và `$env:PATH` của Antigravity).
   - Launcher `mochy-discover.exe` từ `.venv\Scripts` vốn nhúng sẵn shebang `#!C:\Users\Admin\mochy-discover\.venv\Scripts\python.exe` và `__main__.py`, nên bản sao tại `Python314\Scripts\mochy-discover.exe` chạy độc lập từ mọi `cwd` mà không tạo process `cmd.exe` trung gian và không trộn gói vào Python toàn cục.
2. **Tạo thư mục `bin` riêng rồi thêm vào Windows User `PATH`** — bị loại vì bắt buộc mở lại terminal mới nhận `PATH` và cần sửa Registry.
3. **Cài gói trực tiếp vào Python 3.14 toàn cục** — bị loại vì dễ xung đột thư viện với các công cụ toàn cục khác (`fastapi`, `PySide6`, `graphifyy`).

## 4. Thiết kế chi tiết (Design)
- **Script cài đặt/gỡ bỏ trong repo:**
  - `scripts/install-global.ps1`: xác minh `C:\Users\Admin\mochy-discover\.venv\Scripts\mochy-discover.exe` tồn tại, tự dò thư mục `Scripts` nằm trong Windows `USER_PATH` (mặc định từ Python gốc hoặc `%LOCALAPPDATA%\Programs\Python\Python314\Scripts`), sao chép `mochy-discover.exe` sang `<Scripts>\mochy-discover.exe` (hỗ trợ `-Uninstall` để xóa sạch khi không dùng nữa), và in đường dẫn đích.
- **Tài liệu & Kiểm thử:**
  - Cập nhật hướng dẫn sử dụng ngắn gọn trong `README.md` (hoặc docstring/help nếu cần — không làm phình `cli.py`).
  - Viết test trong `tests/test_global_launcher.py` kiểm chứng việc chạy launcher từ một thư mục tạm hoàn toàn tách biệt (`cwd=tmp_path`, `mochy-discover.exe --version`, `status --data-dir ...`), đồng thời xác nhận `sys.executable` thực thi vẫn nằm trong `.venv` chứ không phải Python toàn cục.
- **Phần để lại cho bước lập kế hoạch & thực thi:**
  - Chọn cách dò đường dẫn `Scripts` động (ví dụ đọc `sys.base_prefix` của `.venv\Scripts\python.exe` rồi đối chiếu `PATH`) và hỗ trợ tham số `-TargetDir` cho test an toàn mà không ghi đè file hệ thống trong lúc chạy `pytest`.
