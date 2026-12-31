# 模型文件

本仓库不含模型权重（体积大且可公开下载），请自行放到本目录：

| 文件 | 大小 | 来源 |
|---|---|---|
| `yunet.onnx` | 约 227 KB | OpenCV Zoo `face_detection_yunet`（YuNet 人脸检测，2023mar 版本） |
| `sface.onnx` | 约 37 MB | OpenCV Zoo `face_recognition_sface`（SFace 128 维人脸特征） |

官方仓库：<https://github.com/opencv/opencv_zoo>

放置后目录结构：

```
models/
  yunet.onnx
  sface.onnx
```

校验（可选）：

```
python -c "import cv2,os;print(cv2.__version__);print(os.path.exists('models/yunet.onnx'), os.path.exists('models/sface.onnx'))"
```

> 目录与文件路径必须纯英文：OpenCV 的 C++ 层用 ANSI 方式读文件，中文路径会报 `Can't read ONNX file` 甚至崩溃。
