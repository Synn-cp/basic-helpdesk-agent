# Basic Helpdesk Agent — Viet Eventory

## Mục tiêu
Xây dựng **Helpdesk Agent (POC)** hỗ trợ tự động tiếp nhận, phân loại và trả lời yêu cầu của khách hàng cho doanh nghiệp hư cấu **Viet Eventory**.

## Thông tin doanh nghiệp hư cấu
- **Tên doanh nghiệp:** Viet Eventory
- **Lĩnh vực hoạt động:** Cho thuê thiết bị tổ chức sự kiện (bàn ghế, âm thanh, ánh sáng, sân khấu, thảm, backdrop, vách ngăn, gian hàng...) và cung cấp dịch vụ lắp ráp, setup, trang trí gian hàng/sân khấu theo yêu cầu của khách hàng.

## 5 loại yêu cầu khách hàng thường gửi
1. **Tra cứu đơn thuê & lịch giao lắp (`order_lookup`)**: Khách gửi mã đơn hoặc số điện thoại để kiểm tra trạng thái đơn hàng, danh sách thiết bị đã đặt và thời gian giao/lắp đặt.
2. **Kiểm tra thiết bị tồn kho & báo giá dự kiến (`inventory_check`)**: Khách hỏi số lượng còn trống, tình trạng sẵn sàng và giá thuê dự kiến của các hạng mục thiết bị (bàn ghế, loa đài, sân khấu, backdrop...).
3. **Tạo yêu cầu hỗ trợ kỹ thuật / đặt thuê mới (`create_ticket`)**: Khách báo sự cố thiết bị tại sự kiện, yêu cầu hỗ trợ khẩn cấp, hoặc để lại thông tin để nhân viên tạo ticket đặt thuê/setup mới.
4. **Yêu cầu hủy đơn / đổi lịch / hoàn cọc (`refund_cancel`)**: Khách muốn thay đổi ngày tổ chức, đổi thiết bị trong đơn hoặc yêu cầu hủy đơn và hoàn tiền đặt cọc.
5. **Hỏi chính sách & quy định thuê (`policy_inquiry`)**: Khách hỏi về quy định đặt cọc, phí vận chuyển/lắp đặt, chính sách đền bù hư hỏng và thời gian setup/thu hồi thiết bị.
