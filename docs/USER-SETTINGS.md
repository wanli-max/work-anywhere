# 账号设置同步

配色、发送模式、运行中发送、快速模式的运行中投递方式按登录账号保存。相同账号的手机和电脑共享这些偏好；通知权限、草稿和当前机器/会话仍属于设备。

修改即时在本机生效并提交服务端。其他可见页面每10秒检查一次；打开页面、回到前台或恢复网络时立即检查。失败会显示未同步提示，保留本机选择和按账号标记的待保存字段，刷新后也可恢复；网络恢复时只补交这些字段。

首次没有账号记录时，首个设备迁移其现有偏好。服务端原子地初始化一次；后续设备采用账号记录。不同字段的并发修改合并，同字段以服务端最后成功保存为准。已保存的账号设置不因退出登录而删除；本机镜像在退出时清理，避免下个账号继承。

接口GET/POST /api/preferences沿用可信反向代理的登录身份，不接受请求指定另一个用户。仅接受四项枚举偏好，2048字节请求上限。数据位于VOICEIDE_PREFERENCES/settings下的用户哈希文件中，原子替换保存；损坏或不可写时返回明确错误。

发布需一起更新apps/mobile/index.html、services/api/app.py、user_preferences.py及web_auth.py，并让API加载新版。仅更新源码不会使常驻服务自动生效。

验证：python scripts/test_user_preferences.py；node scripts/test_mobile_preferences.cjs（需要PLAYWRIGHT_MODULE/CHROME_PATH；可通过PREVIEW_CDP_URL使用真实Linux浏览器）。浏览器脚本使用mock账号API，后端脚本使用真实HTTP和临时账号存储，均不调用模型。
