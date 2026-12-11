# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Chu Văn Hiệp · MSSV: 2A202603382 · Máy đo: 12th Gen Intel(R) Core(TM) i5-12450H, 12 luồng (logical cores), Windows 11, Python 3.13.12

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT:
- **Availability SLI:** tỷ lệ request trả HTTP `200` trên tổng số request hợp lệ đến gateway (`success_rate`), mục tiêu SLO ≥ `0.99` (99%) trong cửa sổ 30 ngày (`submission/slo.json`).
- **Latency SLI:** phân vị `p95` của **TTFT** (Time To First Token, tính từ lúc gateway nhận request đến token SSE đầu tiên, bao gồm hàng đợi, retry và backoff), mục tiêu SLO ≤ `800 ms`, kết hợp theo dõi `good_rate` (request vừa trả `200` vừa có `ttft_ms ≤ 800`).
- **Lý do tách TTFT và TPOT:** Với giao thức streaming (SSE) của dịch vụ CSKH, người dùng cảm nhận độ phản hồi ngay khi chữ đầu tiên xuất hiện (**TTFT**, chịu chi phối bởi hàng đợi decode slot, prefill prompt, retry/backoff). Trong khi đó **TPOT** (Time Per Output Token) quyết định nhịp đọc chữ và tổng thời gian sinh (`total_ms ≈ TTFT + (n_out - 1) * TPOT`). Hai chỉ số bị chi phối bởi các nút cổ chai khác nhau và tối ưu theo hướng khác nhau (prefill/queueing vs. decode throughput); gộp thành một "total latency" sẽ bị nhiễu bởi độ dài câu trả lời (`max_tokens`) và che khuất tình trạng khách phải chờ quá lâu mới thấy phản hồi đầu tiên.

**A2.** p95 TTFT tự tính và so với `results/baseline.json`:
- Từ `results/baseline.json` (137 request, `success_rate = 1.0`, `good_rate = 1.0`, `meets_slo = true`): `ttft_ms` có `p50 = 135.1 ms`, `p95 = 187.7 ms`, `p99 = 247.5 ms`; `tpot_ms` có `p50 = 8.52 ms`, `p95 = 8.61 ms`.
- Tự tính lại từ `results/baseline.requests.jsonl` bằng Python (`ttfts = sorted(r["ttft_ms"] for r in recs if r["status"] == 200)`):
  - Với công thức chỉ số rời rạc giống `vlab/gateway.py` (`ttfts[min(n - 1, int(0.95 * n))]`, tại chỉ số `int(0.95 * 137) = 130`): cho đúng **`187.7 ms`**, **khớp 100%** với `results/baseline.json`.
  - Nếu dùng nội suy tuyến tính `statistics.quantiles(ttfts, n=100)[94]` sẽ ra `190.3 ms` (lệch `+2.6 ms`) do khác phương pháp nội suy phân vị trên mẫu hữu hạn `n = 137`.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút):
- Tổng số phút trong 30 ngày: $30 \times 24 \times 60 = 43{,}200$ phút.
- Với SLO availability = `99%`, error budget = $1 - 0.99 = 1\%$:
  - Theo thời gian: $43{,}200 \times 0.01 =$ **`432 phút`** (7 giờ 12 phút) downtime tương đương trong 30 ngày.
  - Ở lưu lượng 300 req/phút: tổng lưu lượng 30 ngày là $43{,}200 \times 300 = 12{,}960{,}000$ request $\Rightarrow$ budget cho phép tối đa **`129,600 request lỗi`**.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (mỗi bước đo bằng `lab.py chaos`):

| Thay đổi (nguồn tệp) | errors: success / p95 (ms) / amp | outage: success / p95 (ms) / amp | ratelimit: success / p95 (ms) / amp |
|---|---|---|---|
| Starter (`results/before/chaos.json`) | 0.7681 / 168.0 / 1.000x | 0.0000 / None / 1.000x | 0.8519 / 177.8 / 1.000x |
| + `is_retryable` + `max_attempts=3` (`results/before/step1_retry/chaos.json`) | 0.9855 / 169.9 / 1.275x | 0.0000 / None / 3.000x | 0.8519 / 183.2 / 1.309x |
| + `backoff_delay` full jitter & capped `retry-after` (`results/before/step2_backoff/chaos.json`) | 1.0000 / 230.0 / 1.290x | 0.0000 / None / 3.000x | 0.8765 / 1085.4 / 1.469x |
| + `CircuitBreaker` + `fallback-small` (`results/before/step3_breaker_fallback/chaos.json`) | 1.0000 / 226.8 / 1.290x | 1.0000 / 152.0 / 1.217x | 0.8889 / 1511.5 / 1.679x |
| Bản cuối đủ hook + C (`results/chaos.json`) | **1.0000 / 240.4 / 1.290x** | **1.0000 / 150.9 / 1.174x** | **0.8642 / 1077.0 / 1.543x** |

*Nhận xét cơ chế:* Thêm retry ngây thơ cứu ngay `errors` (0.7681 → 0.9855) nhưng làm `outage` nổ amplification lên `3.0x` (retry storm đánh vào model đã chết). Thêm `CircuitBreaker` (`failure_threshold=5`, `reset_s=4.0s`) + `fallback-small` giúp ngắt nhanh `main-large` sau 5 lỗi liên tiếp và chuyển thẳng sang `fallback-small` (`fallback_share = 1.0`), đưa `outage.success_rate` từ `0.0` lên **`1.0`**, p95 TTFT xuống **`150.9 ms`**, và giảm amplification từ `3.0x` xuống **`1.174x`** (≤ 1.6).

**B2.** Status được retry và lý do:
- **Retry:** `408` (Request Timeout), `429` (Too Many Requests), `500`, `502`, `503`, `504` — đây đều là lỗi tạm thời (transient) phía mạng/provider (quá tải nhất thời, chạm bucket tạm thời, kết nối đứt) nên thử lại sau backoff có xác suất thành công cao.
- **Không retry 4xx khác (`400`, `401`, `403`, `404`):** đây là lỗi phía client mang tính tất định (sai payload/model, sai API key, thiếu quyền). Retry chắc chắn thất bại 100%, chỉ làm tăng `amplification` gấp `max_attempts` lần, chiếm dụng thread/socket của gateway và kéo dài độ trễ vô ích cho người dùng.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:
- Trong kịch bản `ratelimit` (ITPM giảm còn 15,000 token/phút/key), provider trả `429` kèm `retry-after ≥ 1 s` (làm tròn nguyên giây).
- Nếu chờ đúng `retry-after` (≥ 1000 ms), request có thể thành công ở lần thử sau nhưng **chắc chắn vượt SLO TTFT 800 ms** (làm `good_rate` tụt dù `success_rate` tăng).
- Số đo chứng minh: ở starter (`results/before/chaos.json`), không retry cho `success_rate = 0.8519`, `good_rate = 0.8519`, `p95 TTFT = 177.8 ms`, `amp = 1.0x`. Khi bật retry với `retry-after` có trần `0.50 s` kèm jitter trong `backoff_delay` (`results/chaos.json`), `success_rate` tăng lên **`0.8642`** (và tới `0.8889` ở bước 3), nhưng các request cần 2 lần thử có tổng delay ~0.9–1.0 s kéo `p95 TTFT` lên **`1077.0 ms`**, khiến `good_rate` còn **`0.7901`** và `amp = 1.543x`.
- **Lựa chọn đánh đổi:** Áp trần `retry-after` ở `0.50 s` (kèm jitter `0.85–1.0x`) thay vì chờ trọn `1–2 s` hay vô hạn. Với 1 lần retry, tổng TTFT (~500 ms + 120 ms ≈ 620 ms) vẫn kịp SLO 800 ms và cứu được phần lớn request gặp 429 nhẹ; chỉ các request chạm 2 lần retry mới vượt SLO. Trong hệ thống thực tế, nên tách chính sách: agent CSKH tương tác ưu tiên fail-fast (chỉ retry nếu `retry-after` còn nằm trong phần dư budget TTFT), còn tenant `batch` ưu tiên hoàn thành nên chờ đủ `retry-after`.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`:
- Theo thông số provider (`main-large`: 6 decode slot) và thời gian phục vụ trung bình đo ở `baseline.requests.jsonl` (`mean_total_ms = 401.57 ms ≈ 0.402 s`), công suất lý thuyết của `main-large` là $6 / 0.402 \approx 14.94\text{ req/s}$.
- Ta chọn **`tenant_rate_per_s = 10.0 req/s`** và **`tenant_burst = 11`**:
  - Đủ rộng cho lưu lượng bình thường của `shop` ở `baseline` (8 req/s trung bình, thực tế Poisson 15 s tạo 137 req ≈ 9.13 req/s; mức `10.0 / 11` đảm bảo `baseline` đạt `success_rate = 1.0`, `meets_slo = true` trong `results/baseline.json`).
  - Vẫn khống chế chặt tenant `noisy` (30 req/s) xuống tối đa 10 req/s sau burst đầu 11 request, để lại ~5 req/s công suất provider cho `shop` (5 req/s) mà không làm nghẽn hàng đợi chung.
- Kết hợp **`max_inflight = 13`** và ngưỡng thích ứng `recent_p95_ttft_ms > 650 ms` (khi `inflight ≥ 7`) trong `should_shed`: 6 slot luôn đầy + tối đa 7 request chờ (thời gian chờ ~7 × 67 ms ≈ 470 ms + 135 ms prefill < 800 ms), đồng thời tạo biên an toàn rộng để burst đầu của `noisy` không đẩy request của `shop` bị shed.

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:
- **Trước khi sửa (`results/before/fairness.json`):** Không có bucket và shedding, 305 request của `noisy` tràn vào hàng đợi chung của provider làm thời gian chờ phình lên ~10 giây:
  - `shop`: `success_rate = 0.9444` (2 request timeout `504`), nhưng **`good_rate = 0.1111`**, **`p95 TTFT = 9988.0 ms`** (88.9% request trễ SLO!).
  - `noisy`: `success_rate = 0.8885`, **`good_rate = 0.0557`**, `p95 TTFT = 9912.0 ms`.
- **Sau khi sửa (`results/fairness.json`):** `TokenBucket` chặn sớm 195 request của `noisy` bằng `429`, và `should_shed` từ chối sớm 5 request bằng `503` (chỉ 1 của `shop`, 4 của `noisy`) thay vì cho vào hàng đợi:
  - `shop`: **`good_rate = 0.9722`** (35/36 request tốt — tăng **8.75 lần**, biên an toàn rộng trên ngưỡng ≥ 0.90), **`p95 TTFT = 395.7 ms`** (giảm **25 lần**, an toàn dưới 800 ms).
  - `noisy`: dù bị giới hạn `429`, **`good_rate` vẫn tăng hơn 6 lần** từ `0.0557` lên **`0.3475`** với `p95 TTFT = 473.4 ms` (mọi request được nhận đều hoàn thành trong SLO thay vì chờ vô ích 10 s).
- **Cơ chế:** Trả `503`/`429` ngay giải phóng ngay lập tức tài nguyên và giữ chiều dài hàng đợi ngắn, đảm bảo các request được nhận đều kịp SLO thay vì kéo toàn bộ hệ thống vào trạng thái xếp hàng vô ích (goodput collapse).

**C3.** Token bucket khi có nhiều replica và bản production:
- Nếu gateway chạy **3 replica** mà dùng `TokenBucket` trong bộ nhớ cục bộ, mỗi replica giữ một bucket riêng `10 req/s` → tổng giới hạn thực tế cho một tenant bị nhân 3 lên **`30 req/s`** (cộng thêm sai lệch nếu load balancer chia không đều).
- **Bản production cần:**
  1. **Trạng thái dùng chung nguyên tử bằng Redis + Lua script:** thao tác đọc `tokens`/`last_ts`, tính lượng nạp lại, kiểm tra và trừ token phải chạy nguyên tử (atomic) trên Redis server để tránh race condition giữa nhiều replica gateway.
  2. **Giới hạn theo token LLM (ITPM/OTPM) thay vì chỉ theo request (RPS):** một request mang prompt 8,000 token tiêu tốn công suất prefill/KV-cache gấp hàng chục lần prompt 100 token; cần ước lượng input token trước khi gọi (và điều chỉnh phần bù theo `gen_ai.usage.output_tokens` sau khi stream xong).

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered:

| Offered (req/s) | Starter goodput (`results/before/ramp.csv`) | Starter p95 TTFT (ms) | Policy goodput (`results/ramp.csv`) | Policy p95 TTFT (ms) |
|---:|---:|---:|---:|---:|
| 4 | 3.50 | 157.2 | 3.50 | 164.6 |
| 8 | 6.33 | 186.9 | 6.33 | 210.4 |
| 12 | 11.83 | 386.4 | 11.83 | 389.3 |
| 16 | **17.00** (đỉnh) | 772.1 | 16.33 | 595.5 |
| 20 | 7.17 (sụp) | 1561.0 | 16.67 | 555.5 |
| 24 | 7.17 | 3171.5 | **16.83** (đỉnh) | 604.0 |
| 28 | **3.00** (17.6% đỉnh) | 5142.4 | **16.67** (**99.0% đỉnh**) | **633.5** |

- **Starter (`results/before/ramp_meta.json`):** `first_step_below_slo_rps = 16`, `max_goodput_rps = 17.0 req/s`. Sau đầu gối 16 req/s, hàng đợi phình nhanh đẩy p95 TTFT lên `5142.4 ms`, khiến goodput ở 28 req/s sụp xuống chỉ còn **`3.0 req/s`** (17.6% đỉnh).
- **Policy mới (`results/ramp_meta.json`):** `first_step_below_slo_rps = 16`, `max_goodput_rps = 16.83 req/s` (giữ trọn 100% good ở 12 req/s). Quan trọng nhất: sau đầu gối, goodput **không sụp** mà đi ngang ổn định quanh `16.33–16.83 req/s`, đạt **`16.67 req/s` tại 28 req/s (= 99.0% `max_goodput_rps`**, vượt xa ngưỡng ≥ 80%) và giữ p95 TTFT luôn dưới **`633.5 ms`**.

**D2.** Kiểm Little's law ($L = \lambda \cdot W$):
- Với `main-large`, số decode slot cố định $S = 6$. Từ `results/baseline.requests.jsonl`, thời gian phục vụ trung bình đo được là $W = \text{mean\_total\_ms} = 401.57\text{ ms} \approx 0.402\text{ s}$ (khớp công thức mô phỏng: `TTFT 0.12 s + 31 × 0.0085 s ≈ 0.384 s` cộng overhead HTTP/SSE).
- Thông lượng tối đa lý thuyết khi bão hoà 6 slot:
  $$\lambda_{\max} = \frac{S}{W} = \frac{6}{0.402} \approx 14.94\text{ req/s}$$
- So sánh với `max_goodput_rps` đo được: `16.83 req/s` (`results/ramp_meta.json`) và `17.0 req/s` (`results/before/ramp_meta.json`). Con số thực đo nhỉnh hơn 14.94 req/s một chút (~12%) do cửa sổ đo mỗi bậc chỉ 6 giây (biến động Poisson có thể hoàn thành nhiều hơn 1–2 request trong biên 6 s và request khởi phát ngay cuối giây thứ 6 vẫn được tính vào `ok` khi hoàn tất). Kết quả hoàn toàn nhất quán với định luật Little.

**D3.** Số replica cho 60 req/s và giả định:
- **Giả định:**
  - Phân bố prompt & độ dài output tương đương baseline (`W ≈ 0.40 s`, công suất bão hoà mỗi replica provider `main-large` là `15 req/s`).
  - Để giữ `p95 TTFT ≤ 800 ms` dưới tải Poisson (tránh đứng sát đầu gối) và có dự phòng N+1 khi một replica bảo trì/lỗi, vận hành mỗi replica ở mức tải an toàn **75% công suất** ($\approx 11.25\text{ req/s/replica}$).
  - Băng thông ITPM/key được cấp tương ứng theo số replica hoặc tách key.
- **Tính toán:**
  - **Provider (`main-large`):** $\lceil 60 / 11.25 \rceil = 6$ replica đang chạy + 1 replica dự phòng N+1 = **`7 replica provider`** (nếu tính sát 100% không dự phòng tối thiểu 4 replica nhưng sẽ vỡ p95 TTFT khi có burst).
  - **Gateway:** gateway là dịch vụ I/O-bound nhẹ (chủ yếu proxy SSE, tính token bucket/breaker). Mỗi replica gateway chịu thoải mái ~30–40 req/s; cần tối thiểu **`2–3 replica gateway`** chạy sau load balancer để đảm bảo High Availability (không single point of failure) và đồng bộ token bucket qua Redis.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`submission/alerts.json`, `results/alerts.json`):
Công thức: $\text{\% budget tiêu} = \text{burn\_rate} \times \frac{\text{long\_window\_min}}{43{,}200}$.
1. **`page-fast`** (`severity: page`, `long = 60m`, `short = 5m`, `burn_rate = 14.4`):
   - Tiêu $14.4 \times \frac{60}{43{,}200} =$ **`2.0%` budget 30 ngày trong 1 giờ** (hết sạch budget sau ~2 ngày nếu không xử lý). Cửa sổ ngắn `5m` (= 1/12 cửa sổ dài) đảm bảo sự cố vẫn đang diễn ra, tự tắt nhanh sau khi khắc phục. Kết quả `results/alerts.json`: page `fast_burn` sau **`34 phút`**, không page `blip`, `noise = 0`.
2. **`page-slow`** (`severity: page`, `long = 360m` [6h], `short = 30m`, `burn_rate = 6.0`):
   - Tiêu $6.0 \times \frac{360}{43{,}200} =$ **`5.0%` budget trong 6 giờ** (hết budget sau 5 ngày). Kết quả `results/alerts.json`: page `slow_burn` sau **`273 phút`**, không page `chronic` hay `blip`, `noise = 0`.
3. **`ticket-chronic`** (`severity: ticket`, `long = 4320m` [3 ngày], `short = 360m` [6h], `burn_rate = 1.0`):
   - Tiêu $1.0 \times \frac{4320}{43{,}200} =$ **`10.0%` budget trong 3 ngày**. Dùng mức `ticket` để xử lý trong giờ hành chính mà không đánh thức on-call. Kết quả `results/alerts.json`: bắt `chronic` sau **`2200 phút`**, `chronic_paged = false`, `noise_pages = 0`.

**E2.** Runbook cảnh báo page nhanh (`page-fast`):
- **Triệu chứng:** Cảnh báo `page-fast` kích hoạt khi burn rate lỗi > `14.4x` đồng thời trên cửa sổ 1h và 5m (tỷ lệ lỗi > 14.4% với SLO 99%, tiêu > 2% budget/giờ). Khách hàng CSKH gặp lỗi `503`/`502`/`429` hoặc timeout.
- **Dashboard & Log cần kiểm tra ngay (5 phút đầu):**
  - Kiểm tra sức khoẻ gateway: `GET /healthz` và `GET /readyz`.
  - Lọc log JSON (`results/*.requests.jsonl`) và trace OTel (`*.spans.jsonl`) theo các trường:
    - `status` & `reason` (`provider_503`, `provider_429`, `breaker_open`, `tenant_rate_limit`, `shed`, `bad_api_key`) để khoanh vùng nguyên nhân.
    - `model` và `fallback` (`gen_ai.response.model`): kiểm tra xem circuit breaker đã mở và chuyển sang `fallback-small` chưa.
    - `tenant` (`app.tenant`): xác định có tenant nào spam bất thường (`noisy`) hay lỗi ảnh hưởng toàn bộ tenant (`shop`, `bank`).
    - `attempts` (`app.attempts`) và `ttft_ms`: phát hiện retry storm (`attempts > 2`) hoặc hàng đợi phình.
- **Các bước giảm thiểu theo thứ tự ưu tiên:**
  1. **Nếu `reason = provider_503` trên `main-large`:** Xác nhận `CircuitBreaker` đang mở và `fallback_model = "fallback-small"` hoạt động; nếu breaker đóng/mở liên tục (flapping), tăng `breaker_reset_s` hoặc ép định tuyến 100% sang `fallback-small` để ổn định dịch vụ.
  2. **Nếu có tenant ồn (`app.tenant` tập trung > 50% lưu lượng):** Hạ ngay `tenant_rate_per_s` và `tenant_burst` cho tenant đó (hoặc tạm khoá key ồn) để bảo vệ `shop`/`bank`.
  3. **Nếu `reason = provider_429` (chạm ITPM):** Giảm `max_attempts` xuống `1–2` để chặn khuếch đại tải, kích hoạt `should_shed` chặt hơn (hạ `max_inflight`) và phân bổ sang API key/region dự phòng.
  4. **Nếu `reason = shed` (tải hợp lệ vượt quá công suất hệ thống):** Kiểm tra xem `max_inflight` hoặc ngưỡng p95 shedding có bị cấu hình quá chặt so với số decode slot hiện có không; nếu provider thực sự bão hoà bởi tải hợp lệ (không phải do một tenant ồn), kích hoạt scale-out bổ sung replica provider (hoặc tạm chuyển tenant ít ưu tiên như `batch` sang `fallback-small` / hàng đợi bất đồng bộ để nhường slot cho `shop` và `bank`).
  5. **Nếu lỗi do triển khai mới (deploy) ở gateway:** Rollback về phiên bản ổn định gần nhất.
- **Khi nào escalate:** Sau **15 phút** giảm thiểu mà burn rate cửa sổ 5m không giảm dưới `14.4`, hoặc cả `main-large` lẫn `fallback-small` đều lỗi đồng thời → escalate lên SRE Lead + Engineering Manager và gửi thông báo sự cố (status page) cho khách hàng `shop`/`bank`.
- **Khi nào đóng sự cố:** Cửa sổ ngắn 5m có tỷ lệ lỗi < 1%, `p95 TTFT ≤ 800 ms` duy trì ổn định ít nhất 15–30 phút, `page-fast` tự tắt và đã tạo ticket viết postmortem trong vòng 48h.

**E3.** Postmortem không đổ lỗi — Sự cố `fast_burn` (≤ 1 trang):
- **Tóm tắt:** Vào ngày 6 (phút `7800` trong chuỗi 30 ngày, `results/alerts.json`), dịch vụ `cskh-agent-gateway` trải qua đợt tăng tỷ lệ lỗi lên **25%** kéo dài **60 phút** (`fast_burn`). Cảnh báo `page-fast` kích hoạt sau **34 phút**, đội trực đã chuyển lưu lượng sang mô hình dự phòng và khôi phục hoàn toàn sau 60 phút.
- **Tác động:** Tỷ lệ lỗi đạt 25% trong 60 phút cao điểm, tiêu thụ **`4.66%` error budget 30 ngày** (`budget_consumed = 0.0466` trong `results/alerts.json`). Không mất dữ liệu khách hàng nhưng một phần phiên CSKH của tenant phải thử lại.
- **Timeline (theo phút mô phỏng trong `results/alerts.json`):**
  - `T+0m` (phút 7800): Tỷ lệ lỗi provider tăng đột biến từ 0.1% lên 25% (burn rate ~25x).
  - `T+34m` (phút 7834): Cả cửa sổ 60m và 5m vượt ngưỡng 14.4x → `page-fast` bắn tới on-call SRE.
  - `T+38m`: On-call kiểm tra log JSON (`reason`, `model`, `attempts`), xác nhận lỗi từ upstream `main-large`.
  - `T+45m`: Áp dụng biện pháp giảm thiểu (cô lập upstream lỗi, điều chỉnh tham số breaker/fallback và giới hạn retry).
  - `T+60m` (phút 7860): Tỷ lệ lỗi trở về mức nền 0.1%, hệ thống ổn định, đóng sự cố.
- **Nguyên nhân gốc giả định:** Một phân vùng backend của provider `main-large` gặp suy giảm tài nguyên làm 25% lời gọi trả `503` ngẫu nhiên. Do lỗi ở mức 25% (không sập 100%), số lỗi liên tiếp không đủ nhanh để mở circuit breaker tức thời trên toàn bộ replica, khiến lỗi lọt về phía client.
- **Điều làm tốt:** Luật `page-fast` (14.4x, 60m/5m) phát hiện đúng sự cố mà không có báo động giả (`noise_pages = 0`); log JSON chuẩn hoá giúp khoanh vùng `reason` và `model` nhanh chóng.
- **Điều cần cải thiện:** Độ trễ phát hiện 34 phút là khá dài khi tỷ lệ lỗi ở mức 25% (vì cửa sổ 60m cần tích luỹ đủ ~34 phút ở mức 25% mới vượt trung bình 14.4%). Circuit breaker đếm lỗi liên tiếp chưa nhạy với lỗi bán phần (partial outage 25%).
- **Action items:**
  1. *Cải tiến Circuit Breaker sang dạng sliding-window error rate* (mở khi tỷ lệ lỗi > 15% trong 20 request gần nhất thay vì chỉ đếm lỗi liên tiếp) — **Owner:** Team Gateway · **Hạn:** +1 tuần.
  2. *Bổ sung cảnh báo sớm hơn (hoặc cân nhắc rule 2%/30m burn 28.8x nếu chấp nhận thêm nhạy)* để rút thời gian phát hiện sự cố 25% xuống dưới 15 phút — **Owner:** On-call SRE · **Hạn:** +1 tuần.
  3. *Tự động hoá runbook chuyển fallback qua feature flag* — **Owner:** SRE Lead · **Hạn:** +2 tuần.

## Ghi chú dùng AI

- **Công cụ sử dụng:** Antigravity.
- **Phạm vi sử dụng:** Hỗ trợ đọc cấu trúc mã nguồn harness (`vlab/`, `lab.py`), gợi ý thiết kế các hook trong `submission/policy.py` (exponential backoff + full jitter, circuit breaker 3 trạng thái, token bucket thread-safe, load shedding), cấu hình luật burn-rate `submission/alerts.json`.
- **Cách kiểm chứng:** Tự chạy toàn bộ kịch bản thực nghiệm trên máy cá nhân (`python check_setup.py`, lưu mốc `results/before/`, chạy từng bước chaos B1–B3, chạy `python lab.py all` và `python -m labkit`), đối chiếu từng con số trong báo cáo trực tiếp với các tệp JSON/CSV/JSONL trong `results/`. Không đưa key hay thông tin nhạy cảm vào prompt.
