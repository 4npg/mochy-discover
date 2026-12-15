# Mochy Discover — Thiết kế hệ thống đề xuất nhạc kiểu Spotify cho Mochy

- **Ngày:** 2026-12-15
- **Trạng thái:** Ready for Review (đã qua bước rà soát độc lập và đối chiếu mã nguồn Mochy Desktop)
- **Thư mục dự án:** `C:\Users\Admin\mochy-discover`
- **Thư mục dữ liệu & cấu hình runtime:** `%LOCALAPPDATA%\mochy-discover\` (có thể ghi đè qua biến môi trường `MOCHY_DISCOVER_HOME` hoặc cờ `--data-dir`)
- **Nền tảng mục tiêu:** Windows (Python 3.14+), tích hợp với **Mochy Desktop** (`C:\Users\Admin\AppData\Roaming\Mochy\Library.json` + MCP server nội bộ) và tự đồng bộ playlist sang **Mochy Android** (`Redmi Note 13 Pro`) thông qua **Mochy Link**.

---

## 1. Mục tiêu, Bối cảnh & Phân tích thuật toán (Spotify vs Mochy)

### 1.1 Ý định & Lý do ("Why")
Người dùng đã chuyển hoàn toàn từ Spotify (tài khoản Free) sang dùng **Mochy** trên máy tính Windows và điện thoại Android (`Redmi Note 13 Pro`). Tuy nhiên, trải nghiệm đề xuất của Mochy hiện tại **hầu như không đưa ra nhạc mới** — người dùng bị kẹt trong vòng lặp các bài quen thuộc, thiếu sự đa dạng và khả năng khám phá theo gu như Spotify.

Mục tiêu là xây dựng một công cụ cục bộ (**`mochy-discover`**) mang trải nghiệm khám phá nhạc mới kiểu Spotify vào Mochy hằng ngày: **đào sâu đúng thể loại đang nghe kết hợp mở rộng có kiểm soát sang các thể loại cầu nối liên quan** (ví dụ: Pop → Ballad / Indie / R&B), không lặp lại bài đã nghe hay bài gợi ý gần đây, hoạt động đồng nhất trên cả PC lẫn điện thoại, và điều khiển gọn nhẹ hoàn toàn qua CLI + giao diện ASCII trên terminal.

### 1.2 So sánh cấu trúc thuật toán: Spotify vs Mochy hiện tại
Phân tích trực tiếp mã nguồn chính thức của Mochy Desktop (`ryukeicii/Mochy-Desktop`: `core/src/recommend/mod.rs`, `genres.rs`, `backend.rs`, `sections.rs`), Mochy Android (`realidkroo/Mochy-Music`: `HomeRecommender.kt`, `QueueRecommendations.kt`), và dữ liệu thực tế tại `C:\Users\Admin\AppData\Roaming\Mochy\Library.json` (**1.148 bài**, **642 lượt phát / 439 bài khác nhau trong 30 ngày**, **303 bài thích**, **62 lượt skip**, gu chính là V-Pop / Indie Việt / Rap Việt xen C-Pop & K-Pop):

| Tầng kiến trúc | Spotify (tham chiếu) | Mochy hiện tại (Desktop & Android) | Điểm nghẽn gây thiếu nhạc mới |
| :--- | :--- | :--- | :--- |
| **1. Tín hiệu người dùng (Taste Profile)** | Trọng số theo thời lượng nghe trọn bài (`>30s` dương, skip sớm âm), độ mới, ngữ cảnh phiên nghe, tách nhiều cụm gu độc lập. | Đếm lượt phát theo suy giảm mũ `exp(-age/14)` + cộng phẳng `1.5` cho 50 bài like gần nhất; **bỏ qua hoàn toàn `listenedMs` / tỉ lệ nghe trọn bài**. Tất cả gu bị trộn thành 1 danh sách phẳng. | Bấm nghe lướt 6 giây tính điểm ngang nghe hết bài; các gu khác biệt (V-Pop, Rap Việt, C-Pop, K-Pop) bị trộn lẫn làm loãng hạt giống. |
| **2. Xử lý tín hiệu âm (Skips)** | Phạt mềm theo ngữ cảnh phiên nghe và cụm gu; học liên tục qua reward/regret. | Skip `<30s` (và `<50%` bài) chặn cứng bài 14 ngày; skip nghệ sĩ `>=3` lần chặn cứng nghệ sĩ toàn cục. | Thiếu phản hồi mềm; không học ngược xem loại gợi ý nào đang hiệu quả hay bị skip. |
| **3. Truy hồi ứng viên (Retrieval)** | Đa tầng: lọc cộng tác toàn cầu + embedding âm thanh + NLP văn bản + mở rộng đồ thị nhiều bước + phát hành mới mở rộng. | **1-hop YouTube Music InnerTube** (`related` của top 4 bài + `radio` của top 3 nghệ sĩ) + tra iTunes tìm 1 genre rồi ánh xạ vào bảng cứng **24 thể loại không có V-Pop**. | Đồ thị 1-hop YouTube Music cho V-Pop quay vòng quanh đúng ~40–60 bài viral quen thuộc; tra genre bị gãy với V-Pop hoặc ném ra `NewGenre` hoàn toàn lệch gu. |
| **4. Xếp hạng & Đa dạng hóa (Ranking / BaRT)** | Chấm điểm đa tín hiệu + contextual bandit (BaRT) cân bằng khai thác/khám phá + tối ưu mạch chuyển bài liên tiếp (RL). | `pick()` chia 75% chưa nghe / 25% đã nghe rồi **xáo trộn ngẫu nhiên (`rng.shuffle`)**, không có điểm đồng thuận đa nguồn, không có sweet-spot độ phổ biến, không có trí nhớ chống lặp giữa các ngày. | Không phân biệt được bài lạ chất lượng cao (deep cuts) với rác/hit nghe mòn; refresh hôm sau lại lặp bài hôm trước. |
| **5. Autoplay / Radio & Bố cục Home** | Radio & Daily Mixes thích ứng theo phiên, đẩy khám phá nổi bật. | Desktop Autoplay dùng nguyên `RDAMVM<id>` của YouTube không lọc bài đã nghe lặp; Home đẩy 6–7 hàng nghe lại (`Recently played`, `Most played`, `History`, `Don't forget`) lên trước hàng khám phá. | Người dùng hiếm khi chạm tới bài thực sự mới khi nghe hàng ngày. |

---

## 2. Mục tiêu, Phi mục tiêu & Điều tuyệt đối tránh

### Goals (Mục tiêu)
1. **Nhạc mới phong phú mỗi ngày ngay trong Mochy:** Tự động làm mới các playlist ghim sẵn ở mục **Pinned** trên Home (và tự động đồng bộ sang Android `Redmi Note 13 Pro` qua Mochy Link):
   - **`Discover Daily`** (25 bài): **95–100% bài chưa từng nghe**, cân bằng giữa các cụm gu, ưu tiên khám phá nghệ sĩ/bài ít mòn.
   - **`Daily Mix 1..3`** (tối đa 3 playlist, mỗi playlist 25 bài): Tách sạch theo các cụm gu phát hiện từ lịch sử nghe, mỗi mix pha **~70% nhạc mới + ~30% nhạc quen** để giữ mạch nghe tự nhiên kiểu Spotify Daily Mix.
2. **Mở rộng gu thông minh (Same Genre + Adjacent Genre Bridges):** Không chỉ xoay quanh cùng nghệ sĩ mà mở rộng 2-hop và đi qua **bản đồ thể loại cầu nối** (ví dụ V-Pop → V-Ballad / Indie Việt / R&B Việt / Acoustic; Rap Việt → Melodic Rap / Alt R&B; C-Pop → Mandopop Ballad / OST; K-Pop → K-R&B / K-Indie).
3. **Smart Radio theo yêu cầu qua Mochy MCP:** Khi Mochy Desktop đang chạy, có thể bơm ngay ~15 bài mới hợp vibe từ bài đang phát (`now_playing`) hoặc một hạt giống chỉ định thẳng vào hàng chờ mà không cần đụng file `Library.json`.
4. **Học ngược từ hành vi thực tế:** Theo dõi xem người dùng nghe trọn, thích, hay skip các bài mà tool từng gợi ý trong Mochy để tự điều chỉnh trọng số nguồn và thể loại cầu nối cho các ngày sau (contextual bandit nhẹ).
5. **An toàn tuyệt đối cho dữ liệu Mochy:** Không làm hỏng, không mất lịch sử nghe/like/playlist gốc trong `Library.json`, không làm bẩn bộ đếm thống kê (`playCount`, `listenedMs`), không xung đột ghi đè với trạng thái RAM của Mochy đang mở.
6. **Gọn nhẹ 100% trên CLI + giao diện ASCII terminal:** Không chạy web server nền nặng máy; có các lệnh CLI rõ ràng kèm màn hình ASCII tương tác để theo dõi cụm gu, xem lý do gợi ý từng bài, đổi cấu hình, kích hoạt refresh / apply / Smart Radio.

### Non-Goals (Phi mục tiêu)
- Không kéo playlist hay gọi API từ Spotify (người dùng không có Spotify Premium và đã bỏ Spotify).
- Không fork hay build lại ứng dụng Mochy Desktop (Rust) hay Mochy Android (APK).
- Không tự xây trình phát âm thanh hay giải mã stream độc lập — mọi bài hát được phát trực tiếp bằng Mochy qua YouTube Music `videoId`.
- Không bắt buộc API key trả phí hay đăng nhập tài khoản bên thứ ba trong bản v1 (chỉ dùng nguồn công khai miễn phí: Deezer Public API + YouTube Music InnerTube không đăng nhập).

### Anti-Goals (Thất bại dù code chạy được)
- Đề xuất lại bài đã nghe, đã skip, hoặc đã từng gợi ý trong vòng **30 ngày** vào `Discover Daily`.
- Lọt các bản rác (*sped up, slowed, reverb, nightcore, 8D, karaoke, instrumental, remix không mong muốn, live chất lượng thấp, fancam, shorts, video không phải bản thu âm*).
- Đẩy thể loại hoàn toàn lệch gu (như Country, Heavy Metal, Dangdut cho người nghe V-Pop/Ballad).
- Xóa nhầm playlist cá nhân của người dùng, làm tăng giả `playCount`/`listenedMs`, hoặc để Mochy đang chạy ghi đè làm mất dữ liệu khi cập nhật `Library.json`.

---

## 3. Các hướng tiếp cận đã cân nhắc (Approaches)

### Các hướng đã loại bỏ sớm
- **Kéo playlist hằng ngày từ Spotify cá nhân:** Loại — API chính thức của Spotify đã khóa `/recommendations`, `audio-features`, `related-artists` và không cho đọc `Discover Weekly`/`Daily Mix`/`Daylist`; tạo app developer bắt buộc có Premium; cookie trình duyệt (`sp_dc`) dễ hết hạn/vi phạm ToS; và vì người dùng đã đổi hẳn sang Mochy nên gu bên Spotify sẽ đóng băng.
- **Viết module `.zip` / web module cho Mochy Desktop:** Loại — mã nguồn `core/src/modules.rs` của Mochy Desktop xác nhận hệ thống module Desktop chỉ hỗ trợ `search`, `stream`, `lyrics`, `metadata`, `shader`, hoàn toàn không có hook cho Home feed hay Autoplay/Queue.

### 3 hướng khả thi đã so sánh
1. **Hướng 1 (ĐÃ CHỌN): Bộ máy Discovery cục bộ (`mochy-discover`) sinh Daily Discover + Daily Mixes ghi an toàn vào `Library.json` + Smart Radio qua Mochy MCP + CLI/ASCII TUI.**
   - *Ưu điểm:* Giữ nguyên app Mochy chính chủ (auto-update thoải mái), playlist local được **Mochy Link tự đồng bộ sang Android (`Redmi Note 13 Pro`)**, có SQLite lưu lịch sử chống lặp 30 ngày & trạng thái học bandit, tốc độ tinh chỉnh thuật toán rất nhanh.
   - *Đánh đổi:* Không thay đổi được các hàng đề xuất mặc định do app tự vẽ trên Home hay nút Autoplay gốc; cần cơ chế kiểm tra tiến trình Mochy khi ghi `Library.json` (ghi lúc tắt app hoặc `--apply-restart` / dùng MCP khi app đang mở).
2. **Hướng 2 (Không chọn): Fork & nâng cấp trực tiếp `ryukeicii/Mochy-Desktop` (Rust).**
   - *Ưu điểm:* Tích hợp 100% vào Home & Autoplay gốc trên PC, không có vấn đề đồng bộ file `Library.json`.
   - *Đánh đổi:* Chỉ cải thiện trên Windows (không sang Android), mất auto-update và phải rebase/compile lại mỗi khi bản Desktop v1.0.x cập nhật.
3. **Hướng 3 (Không chọn): Viết `.mochypck` (`ServiceIntegrationModule`) cho Mochy Android.**
   - *Ưu điểm:* Thay thế trực tiếp `Slot.Home` & `Slot.Queue` trên điện thoại theo chuẩn plugin chính chủ Android.
   - *Đánh đổi:* Hoàn toàn không chạy được trên Windows Desktop; chạy trong `isolatedProcess` sandbox không đọc trực tiếp DB lịch sử nội bộ của Mochy Android.

**Lý do chọn Hướng 1:** Phục vụ đồng thời cả Windows Desktop lẫn Android qua Mochy Link, bảo toàn hoàn toàn khả năng cập nhật của Mochy gốc, giải quyết trực tiếp bài toán "mỗi ngày có nhạc mới chất lượng cao để nghe ngay", và giữ lõi thuật toán độc lập để sau này có thể mở rộng thêm nếu cần.

---

## 4. Ràng buộc kỹ thuật & Hợp đồng giao tiếp với Mochy

### 4.1 Hợp đồng tệp `Library.json` (đã xác minh từ `core/src/library/mod.rs` & `youtube/models.rs`)
- **Đường dẫn mặc định:** `%APPDATA%\Mochy\Library.json` (`C:\Users\Admin\AppData\Roaming\Mochy\Library.json`).
- **Các trường chính đọc vào:**
  - `songs`: `Record<videoId, LibrarySong>` gồm `id`, `item` (`SongItem`), `likedAt`, `lastPlayedAt`, `playCount`, `listenedMs`.
  - `events`: mảng `{ songId, playedAt, playTime? }` (`playTime` đơn vị ms; có thể vắng mặt hoặc `0` nếu cũ).
  - `skips`: mảng `{ songId, artists: string[], at: int64_ms }`.
  - `playlists`: mảng `LocalPlaylist`.
- **Lược đồ `LocalPlaylist` khi ghi ra (đã xác minh `serde` từ `core/src/library/mod.rs`):**
  ```json
  {
    "id": "mochy-discover-daily",
    "name": "Discover Daily",
    "createdAt": 1797300000000,
    "songIds": ["videoId1", "videoId2"],
    "isPinned": true,
    "cover": "bl",
    "description": "25 bài hoàn toàn mới · cập nhật 15/12"
  }
  ```
  - `LocalPlaylist.id` là `String` tự do (cả Rust `serde` trên Desktop lẫn Room/Link trên Android đều chấp nhận slug tùy biến, không bắt buộc UUID).
  - Các mã `cover` hợp lệ của Mochy (`PlaylistCoverStyle`): `"bl"` (Bloom), `"gt"` (GradientTop), `"gb"` (GradientBottom), `"bd"` (Backdrop).
  - Playlist do công cụ quản lý dùng **ID cố định** (`mochy-discover-daily`, `mochy-discover-mix-1`, `mochy-discover-mix-2`, `mochy-discover-mix-3`) để mỗi ngày cập nhật đè đúng vị trí, **không bao giờ chỉnh sửa hay xóa playlist có ID khác**. Khi số cụm gu thu hẹp (ví dụ từ 3 xuống 2), playlist thừa (`mochy-discover-mix-3`) được xóa khỏi mảng `playlists`.
- **Lược đồ `SongItem` bắt buộc khi chèn bài mới vào `Library.json.songs` (đã xác minh `youtube/models.rs`):**
  ```json
  {
    "id": "<11-char-youtube-video-id>",
    "item": {
      "id": "<11-char-youtube-video-id>",
      "title": "...",
      "artists": [{ "name": "...", "id": "UC..." }],
      "album": { "name": "...", "id": "MPREb_..." },
      "duration": 215,
      "thumbnail": "https://...",
      "explicit": false,
      "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
    },
    "likedAt": null,
    "lastPlayedAt": null,
    "playCount": 0,
    "listenedMs": 0
  }
  ```
  - **Quy tắc kiểu nullable của Rust `serde`:** `album` (`Option<AlbumRef>`), `artists[].id` (`Option<String>` — Mochy Link tự hash tên nghệ sĩ nếu `null`), `duration` (`Option<i64>`), `musicVideoType` (`Option<String>`) đều cho phép `null`; `source` bỏ qua khi là bài YouTube (`None`); `thumbnail` bắt buộc là chuỗi không null (`""` hoặc URL); `explicit` là boolean.
  - **Bất biến dữ liệu & Cơ chế dọn rác (`songs` GC):**
    - Trong Mochy Desktop, `LibrarySnapshot` và `Taste::new` chỉ hiển thị/tính bài có `likedAt != null`, `lastPlayedAt != null`, `playCount > 0`, hoặc có trong `events`; vì vậy bài mới chèn vào `songs` với `likedAt: null, lastPlayedAt: null, playCount: 0, listenedMs: 0` **không làm bẩn UI Library hay thống kê nghe**.
    - Chỉ thêm key vào `songs` nếu `videoId` chưa tồn tại, đồng thời ghi nhận danh sách ID do công cụ chèn vào bảng `injected_songs` trong `state.db`.
    - Mỗi lần ghi `Library.json`, chạy **dọn rác an toàn tham chiếu (Reference-Safe GC)**: chỉ xóa các key trong `songs` thỏa đồng thời: (1) có trong `injected_songs`, (2) vẫn chưa từng tương tác (`playCount == 0 && likedAt == null && lastPlayedAt == null && listenedMs == 0`), và (3) không còn được tham chiếu bởi bất kỳ `playlists`, `mirrored`, `events`, `journal`, hay `session.queue` nào. Nhờ vậy `Library.json` không bao giờ phình to theo thời gian.
    - Tuyệt đối không sửa `events`, `journal`, `journalSeq`, `skips`, `settings`, `session`, `mirrored`, `shownMirrored`, `lyricsOffsets` hay bất kỳ trường lạ nào (bảo toàn toàn bộ JSON gốc).

### 4.1b Hợp đồng đồng bộ Mochy Link Desktop ↔ Android (đã xác minh `core/src/link/mod.rs` & `snapshot.rs`)
- **Chiều Desktop → Android (Outbound):** `journal` / `journalSeq` chỉ dùng cho `like`/`unlike`/`play`, **không dùng cho playlist**. Mochy Link tính fingerprint (`playlists_mark`) từ toàn bộ `own_playlists()` trong `Library.json`; khi danh sách playlist hoặc bài hát thay đổi, Desktop tự đẩy nguyên bảng `playlists` kèm đầy đủ metadata bài hát sang Android qua `POST /changes` (`changes_body`). Vì vậy giữ nguyên `journal`/`journalSeq` và cập nhật trực tiếp mảng `playlists` + `songs` (kể cả khi xóa `mochy-discover-mix-3`) sẽ đồng bộ chuẩn sang `Redmi Note 13 Pro` ở lần sync LAN kế tiếp mà không cần tombstone trong `journal`.
- **Chiều Android → Desktop (Inbound):** Khi đồng bộ LAN, `apply_remote` kéo **toàn bộ lượt phát trên Android (kèm `playTime` tính bằng ms)** vào `Library.json.events` và kéo **trạng thái thích** vào `songs[].likedAt`. Tuy nhiên, **danh sách `skips` của Android không đồng bộ về `Library.json.skips`**. Do đó, tầng Taste Profile & Bandit của `mochy-discover` suy luận **skip trên cả Android lẫn Desktop** bằng cách kết hợp `Library.json.skips` **VÀ** các sự kiện trong `Library.json.events` có `0 < playTime < 30_000` và `playTime < duration_ms / 2`.

### 4.2 An toàn đồng thời khi Mochy Desktop đang chạy (đã xác minh `native/src/instance.rs` & `lib.rs`)
Mochy Desktop giữ `StoreData` trên RAM và ghi đè toàn bộ `Library.json` mỗi khi kết thúc bài/like/skip; nó chỉ gọi `reload()` khi người dùng mở tab Library. Do đó:
1. **Phát hiện Mochy đang chạy chính xác trên Windows:**
   - **Không** chỉ kiểm tra `os.path.exists("instance.lock")` vì `instance.rs` **không bao giờ xóa file `instance.lock` khi thoát** — nó giữ khóa mức hệ điều hành (`file.try_lock()`).
   - **Cách kiểm tra đúng:** Thử đặt khóa độc quyền không chặn (Win32 `LockFileEx` với `LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY` qua `ctypes`) lên `%APPDATA%\Mochy\instance.lock` (nếu khóa được thì nhả ngay → Mochy đang **TẮT**; nếu `ERROR_LOCK_VIOLATION` → Mochy đang **CHẠY**). Kiểm tra chéo thêm PID lưu ở dòng 3 của `%APPDATA%\Mochy\instance.addr` (file này được xóa khi thoát sạch) và lấy đường dẫn `.exe` thực tế của PID đó qua Win32 `QueryFullProcessImageNameW` (Mochy Desktop là Rust/wgpu thuần, không sinh tiến trình con WebView2). Lưu `mochy_exe_path` vào `config.toml` sau lần nhận diện đầu tiên.
2. **Khi Mochy đang TẮT:** Sao lưu `Library.json` vào `%LOCALAPPDATA%\mochy-discover\backups\Library-YYYYMMDD-HHMMSS.json` (xoay vòng giữ tối đa 10 bản), đọc mới nhất, chạy cập nhật playlist quản lý + chèn `songs` mới + GC `injected_songs` mồ côi, xác thực lại JSON hợp lệ rồi ghi nguyên tử qua `Library.json.tmp` → `os.replace`.
3. **Khi Mochy đang CHẠY:**
   - **Mặc định (`refresh`):** Tính xong playlist mới và lưu vào bảng `staged_playlists` trong SQLite (`pending_apply = 1`), **không ghi đè bừa lên `Library.json`**. Hiển thị thông báo rõ trạng thái `STAGED` để người dùng chọn:
     - Đợi tác vụ kiểm tra nhẹ định kỳ (Mục 7.2) tự ghi ngay khi Mochy đóng.
     - Chạy `mochy-discover apply --restart` (hoặc phím `a` trong ASCII TUI): gửi `WM_CLOSE` tới cửa sổ chính của PID Mochy và chờ tối đa 4 giây để `instance.lock` nhả ra. **Lưu ý về Close-to-Tray (`native/src/lib.rs`):** Nếu người dùng bật thu xuống khay hệ thống, `WindowEvent::CloseRequested` sẽ ẩn cửa sổ vào tray thay vì thoát tiến trình. Trong trường hợp `instance.lock` vẫn bị giữ sau 4 giây, công cụ **không tự ý kill tiến trình** mà báo rõ người dùng đóng Mochy từ icon khay (Quit) rồi chạy `mochy-discover apply`, hoặc truyền rõ cờ `--restart --force` (chỉ sau khi tạm dừng phát nhạc). Khi Mochy đã thoát sạch, đọc lại bản `Library.json` mới nhất, ghi nguyên tử, rồi mở lại đúng file `.exe` của Mochy.
     - Phát ngay bản vừa sinh qua **MCP** (`mochy-discover play daily` hoặc phím `p` trong TUI) mà không cần tắt app.

### 4.3 Hợp đồng giao tiếp MCP nội bộ (đã xác minh `core/src/mcp/transport.rs`, `tools.rs`, `native/src/mcp.rs`, `shell/mcp.rs`)
- **Điều kiện bật:** Người dùng bật công tắc `Settings → Integrations → MCP` trong Mochy Desktop (nếu tắt, các lệnh MCP báo hướng dẫn bật rõ ràng; pipeline tạo playlist vẫn hoạt động bình thường).
- **Metadata kết nối trên Windows:** `%LOCALAPPDATA%\mochy\mcp-endpoint.json`:
  ```json
  { "host": "127.0.0.1", "port": 54321, "token": "<64-hex>", "pid": 12345 }
  ```
- **Giao thức TCP JSON-line:** Mỗi lệnh mở 1 kết nối TCP tới `(host, port)`, gửi 1 dòng JSON kết thúc bằng `\n`:
  ```json
  {"name": "queue_add", "arguments": {"video_ids": ["id1", "id2"], "position": "next"}, "token": "<64-hex>"}
  ```
  và nhận 1 dòng JSON trả về `{"result": ...}` hoặc `{"error": "..."}` (timeout đọc của server là 2s, timeout thực thi là 30s, tối đa 4 kết nối đồng thời).
- **Hành vi runtime & ràng buộc đã xác minh từ mã nguồn:**
  - **Hỗ trợ `video_id` chưa có trong `Library.json`:** Có (`resolve_song` trong `native/src/mcp.rs` tự phân giải trực tiếp qua InnerTube và fallback sang `SongItem` tối giản nếu lỗi, không làm sập cả batch).
  - **Giới hạn tốc độ & kích thước lô (Author call):** Server cho tối đa 10 ID/lệnh và rate limit `queue_add` là **30 track / cửa sổ trượt**, nhưng `resolve_song` chạy tuần tự từng ID trong một timeout 30s. Vì vậy client luôn chia lô **5 `video_id` mỗi lần gọi `queue_add`** để tránh timeout khi InnerTube chậm mà vẫn thoải mái nằm dưới ngưỡng 30 track cho cả Smart Radio (15 bài) lẫn playlist (25 bài).
  - **Thứ tự chèn khi `position = "next"`:** Trong một lệnh `[A, B, C]`, `shell/mcp.rs` đảo ngược để chèn ra `[current, A, B, C]`; do đó khi gửi nhiều lô nối tiếp với `position = "next"`, lô gửi sau sẽ chen **lên trước** lô gửi trước. Client **bắt buộc gửi các lô theo thứ tự đảo ngược** (ví dụ `[11..15]` → `[6..10]` → `[1..5]`) để giữ nguyên thứ tự mạch BPM! Với `position = "end"` thì gửi xuôi bình thường.
  - **Luồng lệnh `play` & `queue_clear`:**
    - `play <daily|mix1..3>` (mặc định, giữ queue hiện tại): gửi `queue_add(..., position="next")` theo lô 5 đảo ngược.
    - `play <daily|mix1..3> --replace`: gọi `play_now({"video_id": first})` → `queue_clear({"confirm": true})` (xóa sạch hàng chờ sau bài đầu, lưu ý server từ chối nếu đang điều khiển điện thoại từ xa) → `queue_add(..., position="end")` theo lô 5 xuôi cho các bài còn lại.
  - **Lược đồ phản hồi đọc:**
    - `now_playing` → `McpState`: `{ track: { video_id, collection_id, subtitle, title, artists, album, duration, kind, rating }, status: "stopped"|"loading"|"playing"|"paused", position_seconds, current_index, queue_total, shuffle, repeat, volume, seeking, playback_error? }`. Khi chưa phát bài nào: `status == "stopped"`, `track.video_id == ""`, `current_index == -1`.
    - `queue_list` (`{ offset?, limit? }`, max 50) → `McpPage`: `{ items: McpTrack[], total, offset, current_index, recommendations_start }`.

### 4.4 Nguồn dữ liệu bên ngoài (Miễn phí, không cần API key)
1. **Deezer Public API (`https://api.deezer.com`):**
   - `/search/artist?q=...&limit=5` (ánh xạ nghệ sĩ từ Mochy sang `deezer_artist_id`)
   - `/artist/{id}/related?limit=15` (đồ thị nghệ sĩ tương tự 1-hop & 2-hop)
   - `/artist/{id}/radio?limit=25` (track hàng xóm đa nghệ sĩ)
   - `/artist/{id}/top?limit=15` (lấy deep cuts hạng 3..15 thay vì chỉ hit #1)
   - `/artist/{id}/albums?limit=10` (phát hiện phát hành mới 6 tháng gần đây)
   - `/track/{id}` (lấy `bpm`, `rank` popularity, `release_date`, `duration`, `explicit_lyrics`, `album.genre_id`)
   - Giới hạn tốc độ an toàn: tối đa ~4 req/giây + backoff khi gặp quota code `4` + cache SQLite (nghệ sĩ/related 14 ngày, track metadata 30 ngày, radio 3 ngày, albums 3 ngày).
2. **YouTube Music InnerTube (`https://music.youtube.com/youtubei/v1/`, client `WEB_REMIX`, không cần đăng nhập):**
   - `next` (`videoId` / `RDAMVM<id>`) → lấy `related` browseId và danh sách radio mix.
   - `browse` (`related` browseId, `UC...` artist page → top songs, discography albums/singles, mục *"Fans might also like"*).
   - `search` (lọc bài hát `Songs` để map ứng viên từ Deezer sang `videoId` phát được + tìm theo từ khóa thể loại cầu nối và playlist cộng đồng).
   - Rate limit an toàn: concurrency tối đa 4 (giống `Semaphore(4)` của Mochy), timeout 15s, retry có backoff với lỗi tạm thời, cache SQLite (ánh xạ track→`videoId` 30 ngày, trang nghệ sĩ 7 ngày, `related` 3 ngày).

---

## 5. Đặc tả chi tiết thuật toán đề xuất (4 tầng)

```text
┌───────────────────┐    ┌───────────────────────┐    ┌────────────────────────┐    ┌────────────────────────┐
│ 1. TASTE PROFILE  │───►│ 2. RETRIEVAL (3 LỚP)  │───►│ 3. RANKING & BANDIT    │───►│ 4. ASSEMBLY & SYNC     │
│ • Weight theo     │    │ • 60% 2-hop Same-Eco  │    │ • Khớp YTM videoId     │    │ • Discover Daily (25)  │
│   completion ×    │    │   (Deezer + YTM)      │    │ • Lọc rác & video      │    │ • Daily Mix 1..3 (25)  │
│   exp(-age/21)    │    │ • 30% Bridge Genres   │    │ • Loại bài đã nghe +   │    │ • Smart Radio MCP (15) │
│ • Soft skip       │    │   (Pop→Ballad/Indie…) │    │   chống lặp 30 ngày    │    │ • Lưu lý do (explain)  │
│ • Tách 2-3 cụm gu │    │ • 10% Fresh Releases  │    │ • Consensus + SweetPop │    │ • Ghi an toàn + Sync   │
│   tự động         │    │   (≤180 ngày, 1-hop)  │    │   + Thompson Sampling  │    │   Android (Mochy Link) │
└───────────────────┘    └───────────────────────┘    └────────────────────────┘    └────────────────────────┘
```

### 5.1 Tầng 1 — Taste Profile & Tách cụm gu (Taste Clustering)
1. **Chấm điểm từng lượt nghe (`events` + `songs`):**
   - Tính tỉ lệ nghe trọn bài $c$:
     - Nếu `event.playTime > 0` và `song.duration > 0`: $c = \min(1.25, \text{playTime} / (\text{duration} \times 1000))$.
     - Nếu `event.playTime == 0` (sự kiện cũ không ghi `playTime`): ước lượng trung bình từ `song.listenedMs / (song.playCount * song.duration * 1000)` nếu hợp lệ, ngược lại mặc định $c = 0.70$.
   - Hệ số hoàn thành $f(c)$:
     - $c < 0.15$: `0.0` (bỏ qua, coi như mở nhầm/skip ngay)
     - $0.15 \le c < 0.35$: `0.25`
     - $0.35 \le c < 0.75$: nội suy tuyến tính `0.25 → 1.0`
     - $c \ge 0.75$: `1.20` (thưởng nghe trọn bài)
   - Suy giảm thời gian:
     - Trong 90 ngày gần nhất: $d(\text{age}) = \exp(-\text{age\_days} / 21.0)$.
     - Quá 90 ngày (tới 365 ngày) với bài nghe nhiều (`playCount >= 5`): giữ nền nhỏ `0.15` để không quên hoàn toàn gu gốc.
   - Điểm bài đã like: cộng thêm $\max(0.6, 1.5 \times \exp(-\text{like\_age\_days} / 120.0))$.
2. **Xử lý tín hiệu âm (Soft Skip Penalty — gộp cả Desktop & Android):**
   - Nguồn tín hiệu skip: gộp `Library.json.skips` (30 ngày gần nhất, từ Desktop) **VÀ** các bản ghi trong `Library.json.events` (30 ngày gần nhất, bao gồm cả lượt nghe đồng bộ từ Android) có `0 < playTime < 30_000` và `playTime < duration_ms / 2` (bỏ qua bài có `duration < 40s` giống logic Mochy).
   - Bài bị skip trong 30 ngày: loại cứng khỏi ứng viên mới.
   - Nghệ sĩ bị skip: tính `net_skips = skips_30d - floor(completed_plays_30d / 2)`.
     - Nếu `skips_30d >= 4` và `completed_plays_30d == 0`: cấm cứng nghệ sĩ đó làm ứng viên trong 30 ngày.
     - Ngược lại nếu `net_skips > 0`: nhân điểm nghệ sĩ với hệ số phạt mềm $\max(0.15, 1.0 - 0.30 \times \text{net\_skips})$ thay vì cấm tuyệt đối.
3. **Phân cụm gu tự động (`K = 2..3` cụm, tối đa 3 Daily Mix — chỉ dùng Deezer + YTM + dữ liệu cục bộ, KHÔNG dùng MusicBrainz trong v1 [Author call]):**
   - Lấy tối đa 40 nghệ sĩ có tổng điểm cao nhất trong Taste Profile.
   - Với mỗi nghệ sĩ, thu thập:
     (a) **Ngôn ngữ/vùng từ tiêu đề bài hát của nghệ sĩ đó trong `Library.json`** (không chỉ tên nghệ sĩ — vì nghệ sĩ Việt như `Wren Evans`, `GREY D`, `Obito`, `VSTRA` dùng tên Latin nhưng tiêu đề bài hát mang dấu tiếng Việt rất rõ; tương tự phát hiện Hanzi cho C-Pop và Hangul cho K-Pop);
     (b) **Thể loại thô từ Deezer `/album/{id}` `genre_id`** (lấy 1 album tiêu biểu của nghệ sĩ từ kết quả `/artist/{id}/albums`, cache 30 ngày — phân biệt được `Pop`, `Rap/Hip Hop`, `R&B`, `Alternative`, `Jazz`, `Asian Music`) kết hợp bỏ phiếu từ lân cận đồ thị nghệ sĩ;
     (c) **Danh sách nghệ sĩ liên quan từ Deezer & YTM**.
   - Dựng đồ thị tương đồng vô hướng giữa các nghệ sĩ:
     - Có mặt trong danh sách liên quan Deezer hoặc YTM của nhau: `+3.0`
     - Được nghe cạnh nhau trong cùng 1 phiên (cách nhau `<= 30 phút` trong `events`): `+1.0` mỗi lần đồng xuất hiện (tối đa `+3.0`)
     - Cùng nhóm ngôn ngữ bài hát + cùng nhóm thể loại thô Deezer: `+1.5`
   - Chạy gom cụm đồ thị đơn giản, tất định (label propagation / greedy modularity với seed cố định), gộp các cụm quá nhỏ (`<3` nghệ sĩ hoặc `<10%` tổng trọng số nghe) về cụm gần nhất.
   - Nếu thư viện quá ít dữ liệu (`<10` nghệ sĩ hợp lệ, cold-start): gom thành 1 cụm chung + sinh tối thiểu `Discover Daily` và `Daily Mix 1`.
   - Đặt tên cụm tự động từ `(thể loại thô + ngôn ngữ bài hát)` kèm mô tả ghi 2–3 nghệ sĩ đại diện (ví dụ: `Daily Mix 1 · V-Pop & Indie`, `Daily Mix 2 · Rap Việt`, `Daily Mix 3 · C-Pop & K-Pop`).

### 5.2 Tầng 2 — Truy hồi ứng viên 3 lớp (Multi-Source Retrieval)
Tỉ lệ mục tiêu của pool ứng viên đầu vào (có thể chỉnh trong `config.toml`): **60% Cùng hệ sinh thái / 30% Thể loại cầu nối / 10% Phát hành mới**.

1. **Lớp A — Cùng hệ sinh thái 2-hop (60%):**
   - Chọn hạt giống theo cụm bằng **Efraimidis–Spirakis weighted sampling** (ưu tiên điểm cao nhưng xoay vòng mỗi ngày để không bị cứng).
   - **2-hop nghệ sĩ mới:** Từ top nghệ sĩ hạt giống của cụm → lấy nghệ sĩ 1-hop từ Deezer `/artist/{id}/related` + YTM *"Fans might also like"*. Loại bỏ các nghệ sĩ thuộc top 15 người dùng đã nghe dày (riêng với nhánh khám phá thuần cho `Discover Daily`) để đẩy nghệ sĩ hoàn toàn mới vào pool. Với mỗi nghệ sĩ ứng viên, lấy bài từ Deezer `/artist/{id}/top` **hạng 3..15** (deep cuts) + top 1..2 nếu nghệ sĩ hoàn toàn mới với người dùng, kết hợp Deezer `/artist/{id}/radio`.
   - **Hàng xóm bài hát:** Lấy YTM `related` browse page và `RDAMVM` watch mix của 3–4 bài hạt giống có tỉ lệ nghe trọn `>= 0.75` của mỗi cụm.
2. **Lớp B — Thể loại cầu nối liên quan (30% — Adjacent Genre Bridge Map):**
   - Mỗi cụm ánh xạ qua bảng cầu nối mặc định (người dùng có thể sửa/thêm trong `config.toml` hoặc ngay trên ASCII TUI):
     - `v-pop` / `pop (vi)` → `["v-ballad", "indie viet", "r&b viet", "acoustic viet", "lo-fi pop viet"]`
     - `rap viet` / `hip-hop (vi)` → `["melodic rap viet", "r&b viet", "lo-fi hip-hop", "chill rap viet"]`
     - `c-pop` / `mandopop` → `["mandopop ballad", "chinese acoustic", "chinese drama ost", "c-indie"]`
     - `k-pop` → `["k-r&b", "k-indie", "k-ballad", "korean acoustic"]`
     - `pop / jazz / acoustic (intl)` → `["indie pop", "bedroom pop", "neo-soul", "soft ballad"]`
   - Với 2 thể loại cầu nối được chọn (ưu tiên theo điểm Bandit của từng cầu nối), truy vấn YTM `search` theo truy vấn kết hợp `(thể loại cầu nối)` lấy cả bài hát lẫn 1–2 playlist cộng đồng chọn lọc, sau đó trích ứng viên mới.
3. **Lớp C — Phát hành mới mở rộng (10%):**
   - Lấy các album/single phát hành trong **180 ngày gần nhất** từ cả top nghệ sĩ người dùng nghe lẫn các nghệ sĩ 1-hop liên quan (qua Deezer `/artist/{id}/albums` + YTM artist discography), rút 1–2 track tiêu biểu mỗi bản phát hành.

### 5.3 Tầng 3 — Khớp track, Lọc rác, Chấm điểm & Học ngược (Bandit)
1. **Chuẩn hóa & Khớp sang YouTube Music `videoId`:**
   - Ứng viên đã đến từ YTM giữ nguyên `videoId` (chỉ giữ bản audio chính thức `MUSIC_VIDEO_TYPE_ATV` hoặc track có album/không phải video UGC).
   - Ứng viên từ Deezer tìm qua YTM `search` (filter `Songs`) với truy vấn `"<artist> <title>"`, chấm điểm khớp theo: tương đồng tên (Unicode NFKD, giữ dấu tiếng Việt khi so đối xứng + bản bỏ dấu fallback, bỏ hậu tố sạch như `(Official Audio)`), khớp nghệ sĩ chính, và chênh lệch thời lượng `<= 5 giây` (nếu thiếu duration thì `<= 8 giây` hoặc dựa vào độ khớp chuỗi cao `>= 0.85`). Loại bỏ nếu không tìm được bản khớp tin cậy (`score < 0.72`).
2. **Bộ lọc chất lượng cứng (Hard Quality & Novelty Filters):**
   - Loại bỏ tiêu đề/phiên bản khớp bộ từ khóa rác (trừ khi bài gốc hạt giống có đúng từ khóa đó):
     `sped up`, `slowed`, `reverb`, `nightcore`, `8d`, `karaoke`, `instrumental`, `acapella`, `mashup`, `remix`, `cover`, `fancam`, `teaser`, `trailer`, `shorts`, `behind the scenes`, `live at`, `live session`, `concert`.
   - Loại bỏ toàn bộ bài đã xuất hiện trong `recommended_history` (SQLite) trong **30 ngày qua** (cấu hình được `novelty_window_days = 30`).
   - Loại bỏ toàn bộ bài nằm trong `skips` (30 ngày) và nghệ sĩ trong danh sách chặn của người dùng (`blocked_artists` trong `config.toml`).
   - Riêng cho **`Discover Daily`** và phần bài mới của **`Daily Mix`**: loại bỏ 100% bài đã từng xuất hiện trong `Library.json.events`, `liked`, hoặc có `playCount > 0`, đồng thời khử trùng theo cặp chuẩn hóa `(norm_title, primary_artist)` để tránh 2 bản upload khác `videoId` của cùng 1 bài.
3. **Cập nhật phản hồi học ngược (Thompson Sampling Bandit) trước khi xếp hạng:**
   - Mỗi nhánh truy hồi là một **arm**, ví dụ: `cluster_1:2hop_deezer`, `cluster_1:2hop_ytm`, `cluster_1:bridge:v-ballad`, `cluster_1:bridge:indie_viet`, `cluster_1:fresh_releases`.
   - Mỗi arm lưu cặp $(\alpha, \beta)$ trong SQLite (khởi tạo ưu tiên nhẹ $\alpha_0 = 2.0, \beta_0 = 2.0$).
   - Đầu mỗi lần chạy `refresh`, đối chiếu các bài đã được công cụ gợi ý trong **14 ngày qua** với `events`, `songs.likedAt`, `skips` mới phát sinh trong `Library.json` (mỗi sự kiện chỉ chấm 1 lần bằng cờ `evaluated_at`):
     - Nghe trọn (`>= 60%` bài hoặc `>= 90s`): $\alpha \mathrel{+}= 1.0$
     - Được người dùng bấm Like: $\alpha \mathrel{+}= 1.5$
     - Bị skip (`< 30s`): $\beta \mathrel{+}= 1.0$
     - Áp dụng suy giảm nhẹ theo tuần ($\alpha \leftarrow 2 + (\alpha - 2) \times 0.95$, $\beta \leftarrow 2 + (\beta - 2) \times 0.95$) để arm không bị kẹt cứng lịch sử cũ.
4. **Công thức chấm điểm ứng viên:**
   $$\text{Score}(t) = 0.30 \cdot \text{Consensus}(t) + 0.25 \cdot \text{SeedAffinity}(t) + 0.15 \cdot \text{PopSweetSpot}(t) + 0.10 \cdot \text{Freshness}(t) + 0.20 \cdot \text{BanditSample}(\text{arm}(t)) - \text{Penalties}(t)$$
   - `Consensus(t)`: $\min(1.0, \ln(1 + \text{distinct\_sources\_and\_seeds}) / \ln(4))$ — bài được nhiều hạt giống hoặc cả Deezer lẫn YTM cùng đề cử được cộng điểm mạnh.
   - `SeedAffinity(t)`: trung bình có trọng số độ mạnh của các hạt giống sinh ra ứng viên này (nhân hệ số phạt mềm nếu nghệ sĩ có skip).
   - `PopSweetSpot(t)`: hàm chuông dựa trên `deezer.rank` (đỉnh ở vùng tầm trung–khá `rank ∈ [150k..650k]`, giảm nhẹ điểm ở vùng siêu viral `> 850k` để tránh lặp hit mòn tai; nếu không có rank Deezer đặt trung tính `0.65`).
   - `Freshness(t)`: `1.0` nếu phát hành `<= 90 ngày`, `0.7` nếu `<= 180 ngày`, `0.4` nếu `<= 2 năm`, `0.25` cũ hơn.
   - `BanditSample(arm)`: rút mẫu $\text{Beta}(\alpha, \beta)$ (tạo sự cân bằng tự nhiên giữa khai thác arm thắng cao và thăm dò arm ít thử).
   - Mỗi bài lưu chuỗi `reason` cụ thể vào SQLite (ví dụ: `"2-hop via Wren Evans, GREY D · bridge: V-Ballad · consensus: 2 sources"`).

### 5.4 Tầng 4 — Lắp ghép Playlist & Sắp xếp mạch nghe (Sequencing)
- **`Discover Daily` (25 bài):**
  - 100% bài chưa nghe. Phân bổ theo tỉ lệ trọng số các cụm (mỗi cụm hoạt động tối thiểu 4 bài), trong đó ~25–35% là từ lớp Thể loại cầu nối và ~10–15% từ Phát hành mới.
  - Ràng buộc đa dạng: tối đa **1 bài / nghệ sĩ** trong toàn bộ `Discover Daily`.
- **`Daily Mix 1..K` (`K <= 3`, 25 bài mỗi mix):**
  - ~17–18 bài mới (~70%) thuộc cụm đó (gồm cả 2-hop cùng gu + thể loại cầu nối của cụm) + ~7–8 bài quen (~30%) có điểm nghe trọn cao từ chính cụm đó (xoay vòng bài quen giữa các ngày để không ngày nào cũng mở cùng 7 bài cũ).
  - Ràng buộc đa dạng: tối đa **2 bài / nghệ sĩ**, không xếp 2 bài cùng nghệ sĩ liền nhau.
- **Sắp xếp mạch nghe (Flow Sequencing):**
  - Xen kẽ đều bài quen (với Daily Mix) cứ mỗi 2–3 bài mới để giữ cảm giác thân quen ngay từ các bài đầu.
  - Sắp xếp mượt theo BPM (nếu có từ Deezer) bằng bước nhảy nhỏ giữa các bài liền kề (tránh nhảy đột ngột từ Ballad 70 BPM sang Rap 145 BPM rồi tụt lại 70 BPM).
  - Trùng bài giữa các playlist trong cùng một ngày: ưu tiên khử trùng để cùng 1 bài mới không xuất hiện lặp ở cả `Discover Daily` lẫn `Daily Mix`.
- **`Smart Radio` (15 bài, chạy theo yêu cầu qua MCP):**
  - Lấy hạt giống từ bài đang phát (`now_playing`) hoặc cờ `--seed "<tên bài/nghệ sĩ>"`.
  - Xác định cụm tương ứng (hoặc chạy truy hồi trực tiếp 2-hop + cầu nối từ chính hạt giống đó), lấy 80% bài chưa nghe + 20% bài quen hợp vibe, loại trừ các bài đang nằm sẵn trong `queue_list` + `skips`, rồi bơm thẳng vào hàng chờ qua `queue_add(position="next")` theo lô 10 bài.

---

## 6. Giao diện CLI & ASCII TUI nhẹ

### 6.1 Các lệnh CLI chính
- `mochy-discover` hoặc `mochy-discover ui` — Mở màn hình **ASCII TUI tương tác** trên terminal.
- `mochy-discover refresh [--apply-restart] [--dry-run] [--no-apply]` — Chạy toàn bộ pipeline tạo playlist mới cho hôm nay; mặc định tự áp dụng nếu Mochy đang tắt, hoặc stage an toàn nếu Mochy đang mở.
- `mochy-discover apply [--restart] [--force]` — Ghi các playlist đang chờ (`staged`) vào `Library.json` (kèm tùy chọn đóng–ghi–mở lại Mochy Desktop an toàn).
- `mochy-discover radio [--seed "<query>"] [--count 15] [--position next|end]` — Sinh Smart Radio từ bài đang phát trên Mochy (hoặc hạt giống chỉ định) và bơm vào hàng chờ qua MCP.
- `mochy-discover play <daily|mix1|mix2|mix3> [--replace]` — Đẩy ngay playlist đã sinh hôm nay sang Mochy đang chạy thông qua MCP (`play_now` bài đầu + `queue_add` phần còn lại).
- `mochy-discover explain [daily|mix1|mix2|mix3]` — In bảng giải thích chi tiết từng bài (nguồn, hạt giống, thể loại cầu nối, điểm thành phần).
- `mochy-discover status` — In tóm tắt trạng thái Mochy, MCP, các cụm gu hiện tại, hiệu quả từng nhánh Bandit (tỉ lệ nghe trọn vs skip), thời điểm đồng bộ gần nhất.
- `mochy-discover config [show|set <key> <value>|bridge add/remove ...|block-artist <name>]` — Xem và chỉnh nhanh tỉ lệ khám phá, bản đồ thể loại cầu nối, danh sách chặn nghệ sĩ.
- `mochy-discover schedule [install|remove|status]` — Đăng ký/gỡ lịch chạy tự động trên Windows Task Scheduler (`AtLogOn` + khung giờ sáng hàng ngày, mặc định `07:30`).

### 6.2 Phác thảo giao diện ASCII TUI (`mochy-discover ui`)
Dùng hộp khung ASCII/Unicode gọn nhẹ trên terminal (không trình duyệt, không tiến trình web nền, <30 MB RAM, điều khiển bằng phím đơn):

```text
+==============================================================================+
| MOCHY DISCOVER v1.0   Mochy: [RUNNING]   MCP: [CONNECTED]   Sync: [STAGED]   |
+==============================================================================+
| [1] Playlists  [2] Clusters & Bandit  [3] Explain  [4] Bridges & Config      |
+------------------------------------------------------------------------------+
| TODAY'S PLAYLISTS (2026-12-15)               | SELECTED: Discover Daily (25) |
|                                              | #  Track - Artist       Src   |
| > Discover Daily       25 tracks (100% new)  | 01 Doi Minh - Chuot... [2hop] |
|   Daily Mix 1: V-Pop   25 tracks (72% new)   | 02 ... - Obito         [brdg] |
|   Daily Mix 2: Rap VN  25 tracks (68% new)   | 03 ... - VSTRA         [new ] |
|   Daily Mix 3: C/K-Pop 25 tracks (72% new)   | 04 ... - Suni          [brdg] |
|                                              | ...                           |
| CLUSTERS: V-Pop/Ballad(52%) Rap(31%) C/K(17%)| Why #01: 2-hop Wren Evans +   |
| NOVELTY LEDGER: 142 tracks blocked (30d)     |   Deezer radio (consensus 2x) |
+------------------------------------------------------------------------------+
| [r] Refresh  [a] Apply+Restart  [p] Play(MCP)  [m] Smart Radio  [q] Quit     |
+==============================================================================+
```

---

## 7. Cấu hình, Trạng thái cục bộ & Lịch chạy tự động

### 7.1 Cấu trúc dữ liệu cục bộ (`%LOCALAPPDATA%\mochy-discover\`)
- `config.toml`:
  - `mochy_library_path` (mặc định tự dò `%APPDATA%\Mochy\Library.json`)
  - `mochy_exe_path` (tự nhận từ tiến trình đang chạy hoặc quét mặc định `Downloads\Mochy-*.exe`, lưu lại sau lần thấy đầu tiên)
  - `playlist_size` (`25`), `max_daily_mixes` (`3`), `mix_novelty_ratio` (`0.70`), `novelty_window_days` (`30`)
  - `layer_weights`: `{ same_eco = 0.60, bridge = 0.30, fresh = 0.10 }`
  - `bridge_genres`: bảng ánh xạ thể loại gốc → danh sách thể loại cầu nối
  - `blocked_artists`: danh sách nghệ sĩ muốn loại bỏ thủ công
  - `exclude_keywords`: danh sách từ khóa lọc rác (remix/sped up/live/cover...)
- `state.db` (SQLite):
  - `api_cache(cache_key, payload_json, fetched_at, expires_at)` — cache Deezer & YTM theo TTL
  - `track_matches(source_key, video_id, song_json, confidence, updated_at)` — cache ánh xạ sang `SongItem`
  - `recommended_history(video_id, playlist_id, arm, reason, score, recommended_at, evaluated_at, outcome)` — sổ chống lặp 30 ngày + dữ liệu chấm thưởng Bandit
  - `bandit_arms(arm_id, alpha, beta, updated_at)` — trạng thái Thompson Sampling
  - `staged_playlists(playlist_id, name, description, cover, song_items_json, generated_at, applied_at)` — vùng đệm chờ ghi an toàn vào `Library.json`
  - `injected_songs(video_id, first_injected_at, last_referenced_at)` — theo dõi các bài do công cụ chèn vào `Library.json.songs` để chạy GC an toàn khi không còn playlist nào dùng
- `backups/`: tối đa 10 bản sao lưu xoay vòng `Library-YYYYMMDD-HHMMSS.json`.
- `logs/mochy-discover.log`: nhật ký xoay vòng cho các lần chạy nền Task Scheduler.

### 7.2 Lịch chạy hằng ngày & Tự động áp dụng bản staged (Windows Task Scheduler — Author call)
- Lệnh `mochy-discover schedule install` tạo 2 tác vụ gọn nhẹ trên Windows Task Scheduler (chạy ẩn không cửa sổ bằng `pythonw.exe`, **không chạy daemon thường trú tốn RAM**):
  1. **`MochyDiscoverDaily`** (`refresh` tự động, idempotent theo ngày):
     - Trigger 1: **Khi đăng nhập Windows (`AtLogOn`, trễ 30s)** — thường chạy trước khi người dùng mở Mochy, ghi thẳng vào `Library.json`.
     - Trigger 2: **Định kỳ hằng ngày (`07:30`)** — nếu hôm nay đã chạy thành công thì thoát ngay; nếu Mochy đang mở thì lưu vào `staged_playlists` (`pending_apply = 1`).
  2. **`MochyDiscoverApplyStaged`** (`apply --if-staged`, chạy mỗi 30 phút):
     - Kiểm tra cực nhanh (`<20ms`): nếu `pending_apply == 0` hoặc `instance.lock` vẫn đang bị Mochy giữ → thoát ngay lập tức; ngay tick đầu tiên sau khi Mochy đóng → ghi nguyên tử các playlist staged vào `Library.json` (và dọn rác `injected_songs`), để lần mở Mochy tiếp theo có ngay playlist mới và đồng bộ sang Android.

---

## 8. Phân định quyết định: Người dùng chốt vs Đề xuất đã chốt vs Để cho Builder

### Đã được người dùng chốt
- Chọn **Hướng 1**: Bộ máy cục bộ độc lập (không kéo từ Spotify, không fork Mochy Desktop, không làm `.mochypck`).
- Mục tiêu cốt lõi: tăng mạnh lượng nhạc mới đa dạng hằng ngày kiểu Spotify cho cả PC và điện thoại (qua đồng bộ playlist của Mochy Link).
- Chiến lược mở rộng gu: **cùng thể loại kết hợp thể loại cầu nối liên quan** (như Pop → Ballad), không nhảy thể loại lệch gu ngẫu nhiên.
- Giao diện điều khiển: **100% CLI + giao diện ASCII nhẹ trên terminal**, không xây web UI.

### Các đề xuất kỹ thuật của tác giả thiết kế (đã ghi rõ để người dùng rà soát)
- **Ngôn ngữ & thư viện:** Python 3.14 + `httpx` (HTTP async gọn nhẹ cho Deezer & InnerTube) + `sqlite3` (builtin) + `rich` (vẽ bảng/khung ASCII đẹp, hỗ trợ Unicode tiếng Việt/CJK trên Windows Terminal) + `msvcrt` (đọc phím tương tác trực tiếp trên Windows console không cần curses) + `tomllib` (builtin) / `tomli-w` (ghi TOML).
- **Vị trí dự án & dữ liệu:** Mã nguồn ở `C:\Users\Admin\mochy-discover`, dữ liệu runtime/cache/backup ở `%LOCALAPPDATA%\mochy-discover\`.
- **Bộ playlist mặc định:** `Discover Daily` (25 bài, ~100% mới) + tối đa 3 `Daily Mix` theo cụm gu (25 bài, ~70% mới + ~30% quen), quản lý bằng ID cố định, tự ghim `Pinned`.
- **Thời gian chống lặp & học ngược:** Sổ chống lặp 30 ngày; Thompson Sampling Beta(α, β) học từ `events`/`liked`/`skips` trong 14 ngày.
- **Chiến lược ghi `Library.json` khi Mochy đang mở & tự dọn rác:** Dùng khóa mức OS (`LockFileEx`) trên `instance.lock` thay vì kiểm tra tồn tại file; stage an toàn vào SQLite và thêm tác vụ kiểm tra nhanh `apply --if-staged` mỗi 30 phút (`<20ms`, không daemon) để tự ghi ngay sau khi Mochy đóng; nếu `apply --restart` gặp chế độ Close-to-Tray thì báo người dùng chứ không kill ép; chạy GC an toàn cho các bài `injected_songs` chưa từng nghe không còn nằm trong playlist nào.
- **Phạm vi API & MCP:** Chỉ dùng Deezer Public API (kèm `album.genre_id` + phân tích chữ viết tiêu đề bài để tách cụm V-Pop/C-Pop/K-Pop mà không cần MusicBrainz) + YouTube Music InnerTube; MCP gửi `queue_add` theo lô 5 bài (và đảo thứ tự lô khi `position="next"` để bảo toàn mạch BPM).

### Phần để lại cho Builder (tự quyết khi lập kế hoạch & cài đặt)
- Cấu trúc package/module cụ thể bên trong `C:\Users\Admin\mochy-discover\src\mochy_discover\` và cấu hình đóng gói (`pyproject.toml`, console script entry point `mochy-discover`).
- Chi tiết parser JSON cho từng loại renderer của YouTube Music InnerTube (`musicResponsiveListItemRenderer`, `musicTwoRowItemRenderer`, `musicShelfRenderer`, `musicCarouselShelfRenderer`) và chiến lược fallback nếu YouTube đổi minor field.
- Chi tiết thiết kế unit test / mock fixtures (Deezer, InnerTube, `Library.json` round-trip, MCP mock TCP server, Thompson Sampling & clustering tests).
- Thiết kế chi tiết bố cục responsive theo kích thước cửa sổ terminal (tối thiểu 80×24) và cơ chế fallback ASCII thuần nếu terminal không hỗ trợ hộp Unicode.
