# Mochy Discover — Lọc Nhạc Thuần Người & Lưu Trữ Discover Daily Cũ

- **Ngày:** 2026-12-16
- **Kích thước:** Dự án nhỏ nhiều tệp (new iTunes client + strict human-artist gate + playlist archive rotation)
- **Nhánh làm việc:** `main` (`https://github.com/4npg/mochy-discover`)

---

## 1. Mục tiêu & Lý do (Intent & Why)
1. **Loại bỏ nhạc AI / kênh rác phát sinh ngẫu nhiên trong gợi ý:** Thực tế kiểm tra `Library.json` và `state.db` cho thấy các track nghi AI (như `Nguyên R&B - Đêm Giao Mùa`, `NDMT - Chiếc Lá Tình Yêu (Remake Version)`, `Vic Viet Official - That Secret Made Us New`, `V-Ballad - Believe in Me`) chủ yếu lọt qua Layer B (`bridge` search từ khóa thể loại trên YouTube Music với `consensus: 1x`), và nhiều kênh AI vẫn phát hành lên Spotify/Deezer/Apple Music qua nhà phân phối độc lập (`0–25` fan nhưng xả `23–499` album/single). Cập nhật này chặn nhạc AI theo hướng **siết chặt nghệ sĩ có dấu ấn người thật (Hướng 2)**.
2. **Không ghi đè mất playlist `Discover Daily` cũ:** Hiện `write_managed_playlists` thay thế trực tiếp `mochy-discover-daily`, làm mất danh sách hôm qua và xóa các bài chưa kịp nghe khi GC. Cập nhật sẽ sao lưu bản `Discover Daily` cũ sang playlist lưu trữ riêng trong `Library.json` trước khi ghi bản mới.

## 2. Các hướng đã cân nhắc (Approaches)
1. **Cách A — Xác minh đa nguồn miễn phí (Deezer + Apple iTunes) & lọc hồ sơ spam *(Đã chọn)***:
   - Kết hợp đối chiếu chéo miễn phí giữa **Deezer Public API** và **Apple iTunes Search API** (không cần Spotify Premium hay OAuth) cùng bộ lọc hồ sơ "nông trại AI" (`nb_fan`, tỷ lệ `nb_album / nb_fan`, từ khóa AI/tên kênh ghép thể loại) và lưu trữ `Discover Daily` cũ tối đa 14 đợt.
   - *Đánh đổi:* Không mất phí/tài khoản, chặn được cả rác chỉ sống trên YTM lẫn AI farm qua TuneCore/DistroKid; chấp nhận có thể lọc nhầm ca sĩ indie cực mới ngoài `Library.json` chưa đạt ngưỡng fan trên Deezer.
2. **Cách B — Tích hợp thêm Spotify Web API chính thức (`Client Credentials`)** — *Loại*: Từ 02/2026 Spotify Web API Development Mode bắt buộc tài khoản sở hữu phải có Spotify Premium, trong khi người dùng đã ngưng Spotify Premium để chuyển hẳn sang Mochy.
3. **Cách C — Chỉ siết bằng Deezer nội bộ, bỏ Apple iTunes** — *Loại*: Giảm độ tin cậy đối chiếu đa nền tảng khi một track YTM cần kiểm chứng chéo ở catalog ngoài.

## 3. Mục tiêu, Ngoài phạm vi & Ràng buộc (Goals, Non-goals, Anti-goals, Constraints)

### Mục tiêu
- Mọi bài hát **mới (unheard)** lọt vào `Discover Daily`, `Daily Mix 1..3`, và `Smart Radio` (`radio`) ở chế độ mặc định (`human_filter_mode = "strict"`) phải qua cổng xác minh đa nền tảng và uy tín nghệ sĩ.
- Nghệ sĩ đã có lịch sử nghe/like trong `Library.json` của người dùng vẫn được giữ để tránh xóa nhầm gu nghe sẵn có (ví dụ `itsnk`, `Chi Xê`, `Saabirose`).
- Trước khi thay thế `mochy-discover-daily` bằng đợt mới, lưu playlist cũ sang mục lưu trữ không ghim (`isPinned = false`) trong `Library.json["playlists"]`, giữ tối đa `14` bản gần nhất và vẫn tương thích cơ chế GC `injected_songs`.

### Ngoài phạm vi (Non-goals)
- Không gọi Spotify Web API hay scrape/bypass token ẩn của `open.spotify.com`.
- Không phân tích sóng âm bằng ML/DSP local.
- Không lưu trữ bản cũ cho `Daily Mix 1..3` (giữ hành vi thay mới tại chỗ như cũ).
- Không tự sửa/xóa các bài đã nghe từ trước trong lịch sử `Library.json` của người dùng.

### Anti-goals
- Không để việc gọi Apple iTunes (~20 req/phút/IP) làm chậm treo `refresh` hoặc dính 429 hàng loạt do gọi trùng cho mọi raw candidate chưa rank.
- Không làm trùng lặp archive khi người dùng chạy lại `mochy-discover apply` với cùng một playlist đã staged.
- Không làm gãy lệnh `play`, `explain`, TUI khi xuất hiện playlist archive trong `Library.json`.

### Ràng buộc kỹ thuật đã xác minh
- **Apple iTunes Search API:** Miễn phí, không cần key, giới hạn IP khoảng ~20 calls/phút; kết quả phụ thuộc rõ vào `country` (ví dụ `Wren Evans - Để Ý` chỉ trả đúng khi `country=VN`, không ra trên `country=US`).
- **Ngưỡng thời gian Task Scheduler (`scheduler.py`):** Task `MochyDiscoverDaily` có `ExecutionTimeLimit = PT10M` (10 phút), nên không thể để retry iTunes kéo dài khi bị rate-limit/429.
- **Tương thích `config.toml` cũ:** `load_config` đọc `exclude_keywords` cũ từ đĩa nếu file đã tồn tại, nên danh sách từ khóa nhận diện AI cốt lõi phải hoạt động độc lập (built-in trong bộ lọc AI), không phụ thuộc việc user có xóa `config.toml` cũ hay không.

## 4. Thiết kế chi tiết

### 4.1 Mở rộng Clients (`src/mochy_discover/clients/`)
1. **`clients/deezer.py` (`DeezerClient`):**
   - Thêm `search_tracks(query: str, limit: int = 5) -> list[dict[str, Any]]` gọi `/search/track` (cache 14 ngày trong `state.db`), để kiểm chứng bài hát có nguồn từ YTM sang Deezer.
   - Thêm `artist_details(artist_id: int) -> dict[str, Any] | None` gọi `/artist/{id}` (cache 14 ngày trong `state.db`), lấy chính xác `id`, `name`, `nb_fan`, `nb_album` theo artist ID (tránh trùng tên như `Lãng` vs `Lang`).
2. **`clients/itunes.py` (`ITunesClient`) — module mới:**
   - Gọi `https://itunes.apple.com/search` (`media="music"`, `entity="song"`, `limit=5`), share `StateStore` SQLite cache (`itunes:search:<country>:<norm_query>`, TTL 14 ngày; cache miss TTL 3 ngày để retry sau nếu nghệ sĩ mới phân phối).
   - **Rate limiter & backoff:** Giới hạn nhịp an toàn dưới ngưỡng ~20 calls/phút của Apple (`rps=0.30` = tối đa 18 calls/phút mặc định, cấu hình được trong constructor để test chạy nhanh), thử lại có backoff khi `429`/`5xx`/network error (tối đa 2 lần). Phân biệt rạch ròi:
     - HTTP `200` không có kết quả khớp (`status="miss"`): trả kết quả không tìm thấy và cache miss.
     - Lỗi mạng/`403`/`429` sau retry (`status="error"`): không cache âm tính lâu dài, trả trạng thái lỗi để tầng verify đếm circuit breaker và fail-closed cho track đó.
   - **Chọn storefront (`country`):** Chọn `"VN"` cho track có dấu tiếng Việt / cluster `"vi"` (và fallback `"US"` **chỉ khi `status="miss"`**, **không** gọi storefront thứ 2 khi `status="error"`), hoặc ngược lại `"US"` -> fallback `"VN"` với nhạc quốc tế.

### 4.2 Cổng xác minh Nhạc Thuần Người (`src/mochy_discover/engine/human_verify.py`)
Thiết kế pipeline phễu 3 tầng giảm tối đa độ trễ và số request tới Apple iTunes:

1. **Tầng 1 — Lọc cục bộ tức thì (0 network, không điều kiện):**
   - Kiểm tra cả `song.title`, `song.album.name` (nếu có) và **tất cả** `artist.name` của track qua:
     - `is_junk_track` + `cfg.exclude_keywords` (áp dụng cả cho tên nghệ sĩ ở các từ khóa AI/rác nếu cần, ngoại trừ tên bài seed hợp lệ).
     - Bộ từ khóa/regex AI built-in (luôn chạy khi `human_filter_mode != "off"`): `suno`, `udio`, `ai cover`, `ai version`, `ai generated`, `ai music`, `ai song`, `ai vocal`, `ai remix`, `made with ai`, `nhạc ai`, `nhac ai`.
     - Tên nghệ sĩ **trùng nguyên văn** tên thể loại/từ khóa bridge phổ biến (vd `"v-ballad"`, `"v-pop"`, `"r&b viet"`, `"rap viet"`, `"c-pop"`, `"k-pop"`, `"indie viet"`, `"acoustic viet"`, `"lo-fi pop viet"`, `"chill rap viet"`, `"lofi chill"`, `"chill beats"`). *(Không tự chặn từ `"pt. 2/3/4"` trong tên bài hát để tránh loại nhầm các ca khúc phần 2 thật).*
   - **Miễn trừ bài quen & nghệ sĩ đã nghe của user:**
     - Các track đã là familiar (`song.id in taste.heard_song_ids` hoặc `is_familiar=True`) chỉ qua Tầng 1 (`is_junk_track` + `blocked_artists` + AI keywords), **không** chạy kiểm tra Deezer/iTunes.
     - Với track *chưa nghe* từ nghệ sĩ đã có điểm tích cực trong thư viện user (`norm_lead in taste.artist_scores` với `taste.artist_scores[norm_lead] > 0` và không thuộc `blocked` / `hard_ban_artists`): **chỉ miễn ngưỡng `min_artist_fans = 50`**, vẫn phải qua đủ Tầng 1, Tầng 2 (xác minh profile Deezer không phải nông trại AI), và Tầng 3 (khớp chéo Apple iTunes ở chế độ `strict`) đúng như lựa chọn của người dùng.

2. **Tầng 2 — Xác minh hồ sơ nghệ sĩ trên Deezer (nhanh, lọc farm trước khi gọi iTunes):**
   - Tìm track/artist trên Deezer: ưu tiên lấy `artist_id` từ `deezer_track_id` (nếu candidate từ Deezer) hoặc gọi `deezer.search_tracks(f"{lead_artist} {song.title}")` và khớp **chặt** (`artist_similarity >= 0.85` và `title_similarity >= 0.80` dùng helper chuẩn hóa ở `matcher.py` để tránh match bậy như `V-Ballad` -> `Olivia Rodrigo`). Fallback `deezer.search_artist(lead_artist)` chỉ nhận khi `normalize_artist_name(item["name"]) == normalize_artist_name(lead_artist)` rồi gọi `deezer.artist_details(id)`.
   - Kiểm tra chống "nông trại AI" khi đã có profile Deezer (`nb_fan`, `nb_album`):
     - Từ chối ngay nếu `(nb_fan == 0 and nb_album >= 5)` hoặc `(nb_album >= 40 and nb_album > max(20, nb_fan * 2))` (chặn `Nguyên R&B` 0/23, `NDMT` 25/138, `Vic Viet Official` 11/499; giữ an toàn `HUSTLANG Robber` 149/60, `Phương Phương Thảo` 381/61).
     - Với nghệ sĩ unheard có đuôi ghép thể loại đáng ngờ (tên nghệ sĩ kết thúc bằng `" r&b"`, `" ballad"`, `" lofi"`, `" acoustic"`, `" beats"`, `" chill"` — như `Nguyên R&B`), nâng ngưỡng fan tối thiểu riêng lên `max(cfg.min_artist_fans, 200)` trong cả mode `"strict"` và `"standard"`.
   - Trong chế độ **`"strict"`**:
     - Nghệ sĩ chính bắt buộc có profile hợp lệ trên Deezer (cả artist không phải thư viện lẫn artist từ thư viện đều không được thiếu hẳn Deezer hoặc dính spam-farm); nếu **chưa** nằm trong nhóm nghệ sĩ nghe tích cực của user thì còn phải đạt `nb_fan >= cfg.min_artist_fans` (mặc định `50`).
   - Kết quả từng artist được ghi nhớ theo run (và qua SQLite cache 14 ngày) để không kiểm tra lặp nhiều bài cùng nghệ sĩ.

3. **Tầng 3 — Xác minh chéo Apple iTunes & Phân biệt các chế độ (`strict` / `standard` / `off`):**
   - Quét tuần tự theo điểm từ cao xuống thấp trên nhóm unheard đã qua Tầng 1 & Tầng 2, **dừng sớm (stop-early)** ngay khi đủ pool mục tiêu (`playlist_size * (1 + max_daily_mixes) + 25` bài cho `refresh`, `count + 10` cho `radio`).
   - **Ngắt mạch lỗi mạng / `429` (`circuit_breaker`):** Nếu gặp liên tiếp `3` kết quả `status="error"` trên các request không có trong cache iTunes, ngắt mạch không gọi mạng iTunes thêm trong lượt đó (các track đã có sẵn cache hit trong SQLite vẫn tiếp tục được xét, các track chưa cache không thể verify ở `strict` sẽ bị bỏ qua) để không bao giờ vượt quá giới hạn `PT10M` của Task Scheduler.
   - Quy tắc từng chế độ:
     - **`"strict"` (mặc định):** Đòi hỏi đạt Tầng 1 + Tầng 2 (hồ sơ Deezer hợp lệ, không farm, đạt `min_artist_fans` nếu nghệ sĩ mới) **VÀ** Tầng 3 khớp chéo chặt trên Apple iTunes (`title_sim >= 0.80` và `artist_sim >= 0.85`, `status == "hit"`). Nếu iTunes `miss` hoặc `error`, loại track (fail-closed).
     - **`"standard"` (nới lỏng):** Đòi hỏi đạt Tầng 1 + không dính spam-farm Deezer + đạt ít nhất 1 trong 2 catalog:
       - Nếu Tầng 2 tìm thấy track/artist trên Deezer, sạch spam-farm (và sạch ngưỡng nâng `200` nếu đuôi thể loại) và `nb_fan >= min(10, cfg.min_artist_fans)` (hoặc là nghệ sĩ nghe tích cực của user): **CHO QUA & BỎ QUA Tầng 3** (short-circuit không gọi iTunes).
       - Nếu Tầng 2 bị từ chối vì **spam-farm** hoặc đuôi thể loại: **LOẠI NGAY** (không fallback iTunes).
       - Chỉ khi Deezer không tìm thấy profile/track khớp (hoặc `< relaxed_fans` mà không phải spam-farm): mới kiểm tra Tầng 3 Apple iTunes và cho qua nếu `status == "hit"`.
     - **`"off"`:** Chỉ giữ Tầng 1 cơ bản (`is_junk_track` + `blocked_artists`), bỏ qua từ khóa AI bổ sung và các bước kiểm tra Deezer/iTunes.

4. **Điểm gắn vào Pipeline & Bảo vệ chống mất playlist khi iTunes lỗi mạng (`src/mochy_discover/engine/pipeline.py`):**
   - Thêm helper `verify_ranked_tracks(...)` chạy ngay sau `rank_candidates(...)` và trước `assemble_daily_playlists(...)` (trong `run_refresh`) / `assemble_smart_radio(...)` (trong `run_smart_radio`).
   - **An toàn khi iTunes lỗi/429 giữa chừng trong `run_refresh`:** Nếu circuit breaker của iTunes bị kích hoạt *và* số track của `Discover Daily` sau khi build nhỏ hơn ngưỡng tối thiểu an toàn khi có sự cố (`max(MIN_DISCOVER_DAILY_TRACKS, cfg.playlist_size // 2)` khi `cfg.playlist_size >= MIN_DISCOVER_DAILY_TRACKS`, ngược lại `MIN_DISCOVER_DAILY_TRACKS`), `run_refresh` **hủy an toàn (abort)** giống nhánh `< MIN_DISCOVER_DAILY_TRACKS` — **không** ghi `Library.json`, **không** ghi `staged_playlists`, và **không** đánh dấu `last_refresh_date` hôm nay để lần chạy sau có thể thử lại.
   - Ghi log thống kê số bài bị loại theo từng lý do (`ai_keyword`, `deezer_unverified`, `deezer_spam_farm`, `itunes_unverified`, `itunes_circuit_breaker`) qua `logger.info`.

### 4.3 Lưu trữ Playlist `Discover Daily` cũ (`src/mochy_discover/mochy_io.py`)
Cập nhật [`write_managed_playlists`](file:///C:/Users/Admin/mochy-discover/src/mochy_discover/mochy_io.py#L501-L590) và [`graceful_restart_apply`](file:///C:/Users/Admin/mochy-discover/src/mochy_discover/mochy_io.py#L631-L694):
1. Nhận tham số `daily_archive_keep: int = 14` (truyền từ `cfg.daily_archive_keep` trong `pipeline.py`).
2. Trước khi [`_replace_managed_playlists`](file:///C:/Users/Admin/mochy-discover/src/mochy_discover/mochy_io.py#L457-L499) ghi đè `mochy-discover-daily`:
   - Kiểm tra xem `existing_playlists` đã có entry `id == "mochy-discover-daily"` với `songIds` khác rỗng và **khác** danh sách `songIds` của `mochy-discover-daily` mới không.
   - Nếu khác (và `daily_archive_keep > 0`): tạo bản sao lưu từ entry `mochy-discover-daily` cũ:
     - `id`: `"mochy-discover-archive-daily-YYYYMMDD-HHMMSS"` tính theo local time của `createdAt` cũ (fallback `now_ms`); nếu ID đã tồn tại trong `existing_playlists` thì thêm hậu tố `-001`, `-002`...
     - `name`: `"Discover Daily (DD/MM)"`; nếu đã có một archive khác mang đúng tên này thì dùng `"Discover Daily (DD/MM HH:MM)"` (hoặc thêm số thứ tự) để không trùng tên trên UI Mochy.
     - `createdAt`: giữ `createdAt` cũ (fallback `now_ms`).
     - `songIds`: giữ nguyên danh sách bài của bản cũ.
     - `isPinned`: `False` (bỏ ghim để thanh ghim chỉ hiện bộ playlist hôm nay).
     - `cover`, `description`: giữ lại từ bản cũ.
3. **Giới hạn giữ tối đa `daily_archive_keep` bản (mặc định 14):**
   - Thu thập toàn bộ playlist trong danh sách cập nhật có `id.startswith("mochy-discover-archive-daily-")`, sắp xếp mới nhất trước (`(-createdAt, -id)`), giữ tối đa `max(0, daily_archive_keep)` bản mới nhất; các bản cũ hơn được bỏ ra khỏi `playlists`.
   - Các `Daily Mix 1..3` và mọi playlist riêng của user vẫn giữ nguyên cách xử lý hiện tại (`_replace_managed_playlists` chỉ thay 4 slot chính, không đụng playlist user).
   - Cơ chế GC hiện có (`_collect_referenced_song_ids` -> xóa `injected_songs` không còn tham chiếu & chưa tương tác) tự động giữ lại toàn bộ bài hát nằm trong 14 archive còn hiệu lực và dọn sạch khi archive quá hạn bị xoay vòng bỏ đi.

### 4.4 Cấu hình & CLI (`src/mochy_discover/config.py`, `src/mochy_discover/cli.py`)
1. Thêm vào `AppConfig` + TOML load/save + `mochy-discover config show` & `config set`:
   - `human_filter_mode: str = "strict"` (`"strict" | "standard" | "off"`)
   - `min_artist_fans: int = 50` (nguyên `>= 0`)
   - `daily_archive_keep: int = 14` (nguyên `>= 0`; `0` = tắt archive)
2. Giữ nguyên mọi lệnh CLI (`refresh`, `apply`, `radio`, `play`, `explain`, `status`, `ui`, `config`, `schedule`) không thay đổi cách gọi cũ.

## 5. Quyết định mặc định & Điểm để lại cho bước lập kế hoạch
- **Các quyết định đã chốt trong spec (bao gồm các lựa chọn kỹ thuật mình tự xử lý để bạn kiểm tra nhanh):**
  - Chế độ mặc định là `human_filter_mode = "strict"` với `min_artist_fans = 50` và quy tắc chống nông trại AI (`nb_album >= 40` & `nb_album > max(20, nb_fan * 2)`, hoặc `nb_fan == 0 & nb_album >= 5`).
  - Nghệ sĩ user đã nghe và có điểm tích cực trong `Library.json` (`taste.artist_scores > 0`, không bị ban) được miễn ngưỡng `min_artist_fans = 50` nhưng **vẫn** phải qua lọc từ khóa AI, xác minh profile Deezer không phải nông trại, và khớp chéo Apple iTunes ở chế độ `strict`.
  - *(Tự chốt kỹ thuật)* Tốc độ gọi Apple iTunes đặt `rps = 0.30` (<= 18 req/phút, dưới giới hạn ~20 req/phút của Apple), chỉ fallback storefront khi `status="miss"` (không fallback khi `429`/lỗi mạng), và có circuit breaker sau 3 lỗi liên tiếp để tránh kẹt quá `PT10M` của Task Scheduler.
  - *(Tự chốt kỹ thuật)* Nếu circuit breaker của iTunes nổ giữa chừng và `Discover Daily` còn ít hơn `max(MIN_DISCOVER_DAILY_TRACKS, playlist_size // 2)` bài, `run_refresh` tự hủy an toàn để giữ nguyên playlist đầy đủ hôm qua và không đánh dấu đã chạy xong hôm nay.
  - *(Tự chốt kỹ thuật)* Quy tắc chế độ `"standard"`: ngưỡng fan nới còn `min(10, min_artist_fans)` và short-circuit bỏ qua iTunes khi Deezer đạt chuẩn (chỉ kiểm iTunes nếu Deezer miss hoàn toàn, không bypass spam-farm); tách quy tắc đuôi thể loại (`" r&b"`, `" ballad"`, ...) sang kiểm tra sau Tầng 2 với ngưỡng nâng `max(min_artist_fans, 200)` và không chặn nhầm tên bài hát có `"pt. 2"`.
  - Giới hạn verify song song: ngừng gọi iTunes khi đủ quota ứng viên sạch (`playlist_size * (1 + max_daily_mixes) + 25` cho `refresh`, `count + 10` cho `radio`).
  - Prefix ID cố định cho playlist lưu trữ: `"mochy-discover-archive-daily-"`.
- **Phần để lại cho người lập kế hoạch / implementer:**
  - Chi tiết helper matching chuẩn hóa tên nghệ sĩ/bài hát dùng chung giữa Deezer & iTunes trong `matcher.py` hoặc `human_verify.py`.
  - Chi tiết các mock HTTP (`httpx.MockTransport`) và test unit bao phủ cho `ITunesClient`, `DeezerClient`, `human_verify`, `pipeline`, `mochy_io` archive rotation & GC, và `config`/`cli`.
  - Lưu ý kiểm thử: không chạm `C:\Users\Admin\AppData\Roaming\Mochy\Library.json` hay Task Scheduler thật.
