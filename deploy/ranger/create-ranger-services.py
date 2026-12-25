# Đè lên /home/ranger/scripts/create-ranger-services.py của image apache/ranger: bản gốc tạo các dịch vụ mẫu
# (dev_hdfs, dev_hive...) bằng mật khẩu cứng "rangerR0cks!". Mật khẩu admin của PoC khác nên mỗi lần gọi đều sai,
# đủ số lần thì Ranger KHÓA tài khoản admin. Dịch vụ "starrocks" do ranger-init tạo (app/control/ranger_bootstrap.py).
print("[ranger] bỏ qua tạo dịch vụ mẫu (xem ranger-init)")
