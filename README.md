# Substance 3D Sampler MCP

面向 Adobe Substance 3D Sampler 的本地 MCP。外部 MCP 进程只处理工具协议；Sampler 插件通过 `127.0.0.1:9883` 接收长度前缀 JSON，并把所有 `substance_sampler` API 调用切回 UI 主线程。

当前版本针对本机 Sampler 6.0.2（Python 3.11、PySide6），覆盖其可外部操作的 Python API：

- 宿主状态、枚举目录、等待计算与渲染缓存清理
- 工程创建、打开、保存、另存为与资产列举/创建/选择/删除
- 资产名称、元数据、通道、分辨率与材质模型读取，名称/元数据/通道修改
- 滤镜、材质、纹理生成器、导出预设与材质预设检索
- 图层插入、替换、删除、展平、通道、混合通道、预设、默认值及图片用途
- 普通、混合与纹理生成器嵌套参数的读取、修改、重置、暴露和取消暴露
- 参数补丁预检
- 多参数原子修改、写后验证与失败回滚
- 全图层 `$randomseed` 批量设置
- 图片、通道贴图与资源文件的受控导入
- PNG/JPG/TGA/TIF/EXR/SBS/SBSAR 材质导出，以及兼容旧流程的 deprecated `Asset.export`
- 资产/图层不可逆展平和删除操作的显式确认

框架内部的 `run_in_main_thread` 已由插件调度层使用，不单独暴露；没有 `execute_python` 工具。

## 安装

安装外部 MCP：

```powershell
python -m pip install -e .
```

直接同步插件到 Windows 实际“文档”目录下的 Sampler 插件文件夹：

```powershell
pwsh.exe -File .\scripts\install.ps1
```

本机默认目标为 `F:\Documents\Adobe\Adobe Substance 3D Sampler\plugins\SamplerMCP`。脚本更新 Python/QML，但保留已启用的 `config.json` 和用户修改过的 `settings.json`。然后在 Sampler 的 Preferences / Plugins and Scripts 中 Reload；面板显示 `running` 后执行：

```powershell
pwsh.exe -File .\scripts\doctor.ps1
```

MCP 客户端以 stdio 启动：

```json
{
  "command": "python",
  "args": ["-m", "substance_sampler_mcp.server"]
}
```

如果 Python 的 Scripts 目录已加入 PATH，也可以使用安装生成的命令：

```json
{
  "command": "substance-sampler-mcp",
  "args": []
}
```

## 允许目录

另存为默认仅允许 Windows 实际“文档”目录下的 `.ssa`（支持重定向后的文档目录）。在安装插件前编辑 `sampler_plugin\SamplerMCP\settings.json`，或在 Sampler 的插件目录编辑同名文件并重载插件：

```json
{
  "port": 9883,
  "allowed_roots": [
    "$DOCUMENTS",
    "F:\\Resources\\Projects"
  ]
}
```

UNC 路径被拒绝；覆盖现有文件必须显式传入 `confirm_overwrite=true`。

导入源文件和导出目录同样必须位于 `allowed_roots`。贴图导出默认使用 PNG、当前资产分辨率，且不覆盖已有文件；调用 `sampler_list_export_presets` 可查询可用预设。

## 安全修改流程

1. 调用 `sampler_list_layers`，保存返回的 `revision` 和 `layer_ref`。
2. 调用 `sampler_plan_parameter_patch` 检查差异。
3. 使用同一个 `revision`，并原样传入计划结果里的 `expected_values`，调用 `sampler_set_layer_parameters`。
4. 修改成功后 revision 会增加，旧 `layer_ref` 失效；重新列出图层再继续。

随机种子同样先调用 `sampler_plan_seed_randomization`，再把计划返回的 `expected_values` 原样传给 `sampler_randomize_seeds`。

## 测试

```powershell
python -m unittest discover -s tests
```

`probes\sampler_api_probe.py` 可从 Sampler Scripts 面板运行，用于记录新版本 API 的真实对象和参数形态。
