# 云手机配置与使用说明（公开版）

本文仅说明通用配置和使用方法，不包含真实设备编号、账号、代理地址或租约信息。

## 前置条件

- 拥有合法的 DuoPlus 账号及相应设备权限；
- 在 `.env` 中配置自己的 `DUOPLUS_API_KEY`；
- 仅使用获授权的测试或业务设备；
- 不在公开仓库记录设备 ID、账号、IP、代理凭据或到期台账。

## 常用命令

```bash
python duoplus.py list                       # 查看设备状态
python duoplus.py balance                    # 查看账户信息
python duoplus.py proxies                    # 查看自己账号下的配置
python duoplus.py on "DEVICE_NAME" --wait    # 启动指定设备
python duoplus.py off "DEVICE_NAME"          # 关闭指定设备
python duoplus.py shot "DEVICE_NAME" -o a.webp
```

`DEVICE_NAME` 请替换为自己环境中的设备名称。不要将真实输出中的设备标识、账号或网络信息提交到公开仓库。

## Web 页面

启动 `python app.py` 后：

- `/cloud`：设备状态、租约信息、截图与获授权的设备操作；
- `/publish`：素材与文案准备、实时画面检查和人工确认发布。

## 操作原则

- 先使用单台测试设备验证，再扩展到其他设备；
- 发布前检查账号、素材、文案与目标市场；
- 第三方接口有频率限制，保留客户端节流与缓存；
- 不用接口回执替代实际结果核验；
- 设备不用时及时关闭，避免不必要计费；
- 账号、代理与设备配置属于运营敏感信息，只保存在受控环境。
