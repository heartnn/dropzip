# DropZip

轻量级 Windows 拖放式 ZIP 极限压缩工具。将文件或文件夹拖放到程序图标上即可自动打包为 `.zip`，压缩完成后将源文件安全移入系统回收站。

---

## 版本说明

| 可执行文件 | 说明 | 体积特点 |
| :--- | :--- | :--- |
| **`DropZip.exe`** | 内置 `7za.exe`，开箱即用，无需额外依赖 | 较大（含 7za 引擎） |
| **`DropZip-Lite.exe`** | 不内置 `7za.exe`，依靠同目录外置 `7za.exe` 或内置 `libdeflate` 运行 | 轻量小巧 |

---

## 核心特性

* **拖放即压**：支持单个或多个文件/文件夹同时拖放，保留目录结构及空目录。
* **智能防覆盖**：若同目录下已存在同名 `.zip`，自动顺延命名为 `xxx (1).zip`、`xxx (2).zip`……。
* **三级引擎自动调度**：
  1. **同目录外置 `7za.exe`**（最高优先级，方便随时替换升级）
  2. **`onefile` 内置 `7za.exe`**（仅 `DropZip.exe` 包含）
  3. **`libdeflate` (Level 12)**（无 `7za.exe` 时的纯 Python C 扩展回退引擎）
* **终端可视化进度与日志**：实时显示进度条与耗时，完整捕获并输出异常/警告日志。
* **安全清理**：仅在确认压缩完全成功后，才调用系统回收站接口（`send2trash`）移除源文件；中途中断或失败会自动清理半成品 `.zip`。

---

## 使用方法

1. **直接拖放**：选中一个或多个文件/文件夹，直接拖到 `DropZip.exe` 或 `DropZip-Lite.exe` 上即可开始。
2. **命令行调用**：

   ```bat
   DropZip.exe "D:\MyFolder" "D:\notes.txt"
   ```
3. **查看当前生效引擎**：

   ```bat
   DropZip.exe --check
   ```

---

## 从源码运行与打包

### 环境依赖

```bat
pip install deflate send2trash pyinstaller
```

### PyInstaller 打包命令

```bat
:: 1. 主版（内置 7za.exe，需提前将 7za.exe 放在同目录）
pyinstaller --noconfirm --onefile --clean --noupx --name DropZip --add-binary "7za.exe;." DropZip.py

:: 2. 瘦身版（不含 7za.exe）
pyinstaller --noconfirm --onefile --clean --noupx --name DropZip-Lite DropZip.py
```

---

## 注意事项

* **内存占用提示**：当回退至 `libdeflate` 引擎且单个文件超过 `512 MB` 时，由于需要整文件缓冲编码，程序会给出内存占用提示；处理超大文件推荐搭配 `7za.exe` 使用。
* **源文件占用**：若压缩完成后部分源文件正被其他程序打开，程序会跳过该文件并提示未能移入回收站，不会影响已生成的 `.zip`。