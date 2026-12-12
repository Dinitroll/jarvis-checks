#!/bin/bash
# Train a custom openWakeWord model for the wake word "Джарвис" on Google Colab (T4 GPU).
# Usage in a Colab cell:  !wget -qO train.sh <raw url> && bash train.sh
# Re-running continues where it stopped (finished steps are skipped).
set -e
trap 'echo "!!! ОШИБКА: скрипт остановился на строке $LINENO"' ERR
W=/content/ww; mkdir -p $W; cd $W
# BIG=1: second, larger model "dzharvis2" (more Russian voices, Russian look-alike negatives, longer training)
if [ "$BIG" = "1" ]; then NAME=dzharvis2; NRU=6000; NRUT=800; NNEG=4000; NS=20000; NSV=3000; STEPS=60000; AUG=2
else NAME=dzharvis; NRU=1600; NRUT=300; NNEG=0; NS=12000; NSV=2000; STEPS=40000; AUG=1; fi
export NAME NRU NRUT NNEG NS NSV STEPS AUG
log() { echo; echo "=================== $* ==================="; }

log "1/8 Установка библиотек"
if [ ! -f .deps_ok ]; then
  apt-get -qq install -y sox ffmpeg >/dev/null 2>&1 || true
  [ -d psg ] || git clone -q https://github.com/rhasspy/piper-sample-generator psg
  [ -d openwakeword ] || git clone -q https://github.com/dscripka/openwakeword
  pip -q install -e ./psg
  pip -q install -e ./openwakeword --no-deps
  pip -q install "datasets==3.6.0" soundfile mutagen torchinfo torchmetrics speechbrain \
      "audiomentations==0.33.0" "torch-audiomentations==0.11.0" pronouncing deep-phonemizer \
      onnx onnxruntime pyyaml tqdm webrtcvad
  pip -q install acoustics || echo "acoustics не встал — будет заменён"
  pip -q install onnx2tf tf_keras onnx_graphsurgeon sng4onnx psutil ai_edge_litert || echo "onnx2tf: часть пакетов не встала"
  M=openwakeword/openwakeword/resources/models; mkdir -p $M
  for f in embedding_model.onnx embedding_model.tflite melspectrogram.onnx melspectrogram.tflite; do
    wget -q -c https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/$f -O $M/$f
  done
  wget -q -c -O psg/models/en_US-libritts_r-medium.pt https://github.com/rhasspy/piper-sample-generator/releases/download/v2.0.0/en_US-libritts_r-medium.pt
  touch .deps_ok
fi

# old train.py imports `generate_samples` from the generator folder; new generator writes 22 kHz -> resample to 16 kHz
mkdir -p shim
cat > shim/generate_samples.py <<'PY'
import os, glob, numpy as np, soundfile as sf
from scipy.signal import resample_poly
from piper_sample_generator.__main__ import generate_samples as _gen
MODEL = "/content/ww/psg/models/en_US-libritts_r-medium.pt"
def to16k(folder):
    for p in glob.glob(os.path.join(folder, "*.wav")):
        a, sr = sf.read(p, dtype="float32")
        if sr != 16000:
            if a.ndim > 1: a = a.mean(1)
            a = resample_poly(a, 16000, sr)
            sf.write(p, a, 16000, subtype="PCM_16")
def generate_samples(*args, model=MODEL, **kw):
    kw.pop("auto_reduce_batch_size", None)
    kw.setdefault("max_speakers", 800)
    _gen(*args, model=model, **kw)
    to16k(kw.get("output_dir") or args[1])
PY
python - <<'PY' || cat > shim/acoustics.py <<'PY2'
import acoustics.generator
PY
import numpy as np
class generator:
    @staticmethod
    def noise(n, color="white"):
        x = np.random.randn(n)
        f = np.fft.rfft(x); k = np.arange(len(f)) + 1.0
        p = {"white": 0, "pink": -0.5, "brown": -1, "blue": 0.5, "violet": 1}.get(color, 0)
        return np.fft.irfft(f * k ** p, n)
PY2
# новый torchaudio убрал set_audio_backend и грузит файлы через torchcodec:
# подменяем info/load на soundfile для всех python-процессов (sitecustomize из shim)
cat > shim/sitecustomize.py <<'PY'
try:
    import types, numpy as np, soundfile as sf, torch, torchaudio
    def _info(p, *a, **k):
        i = sf.info(str(p))
        return types.SimpleNamespace(num_frames=i.frames, sample_rate=i.samplerate,
                                     num_channels=i.channels, bits_per_sample=16, encoding="PCM_S")
    def _load(p, frame_offset=0, num_frames=-1, *a, **k):
        d, sr = sf.read(str(p), start=int(frame_offset), frames=int(num_frames), dtype="float32", always_2d=True)
        return torch.from_numpy(np.ascontiguousarray(d.T)), sr
    torchaudio.info = _info
    torchaudio.load = _load
    torchaudio.set_audio_backend = lambda *a, **k: None
except Exception as e:
    print("sitecustomize: torchaudio patch skipped:", e)
PY
# piper_train лежит в корне репо psg и не ставится pip-ом
export PYTHONPATH=$W/shim:$W/psg:$PYTHONPATH

log "2/8 Импульсные отклики комнат"
if [ ! -f .rir_ok ]; then
python - <<'PY'
import os, numpy as np, scipy.io.wavfile, datasets
os.makedirs("mit_rirs", exist_ok=True)
ds = datasets.load_dataset("davidscripka/MIT_environmental_impulse_responses", split="train", streaming=True)
for row in ds:
    a = row["audio"]; name = a["path"].split("/")[-1]
    scipy.io.wavfile.write(os.path.join("mit_rirs", name), 16000, (a["array"] * 32767).astype(np.int16))
print("RIR:", len(os.listdir("mit_rirs")))
PY
touch .rir_ok; fi

log "3/8 Фоновые шумы (AudioSet)"
if [ ! -f .bg_ok ]; then
  mkdir -p audioset bg16k
  # AudioSet на HF теперь в parquet (раньше были .tar)
  for t in 08 09; do
    [ -f audioset/$t.parquet ] || wget -q -O audioset/$t.parquet https://huggingface.co/datasets/agkphysics/AudioSet/resolve/main/data/bal_train/$t.parquet
  done
python - <<'PY'
import os, io, glob, soundfile as sf, pyarrow.parquet as pq
from scipy.signal import resample_poly
n = bad = 0
for f in sorted(glob.glob("audioset/*.parquet")):
    pf = pq.ParquetFile(f)
    for batch in pf.iter_batches(batch_size=64, columns=["video_id", "audio"]):
        for vid, au in zip(batch.column("video_id").to_pylist(), batch.column("audio").to_pylist()):
            try:
                a, sr = sf.read(io.BytesIO(au["bytes"]), dtype="float32")
                if a.ndim > 1: a = a.mean(1)
                if sr != 16000: a = resample_poly(a, 16000, sr)
                sf.write(os.path.join("bg16k", f"{vid}.wav"), a, 16000, subtype="PCM_16"); n += 1
            except Exception:
                bad += 1
print("фон:", n, "ошибок:", bad)
if n < 100: raise SystemExit("слишком мало фоновых файлов")
PY
  rm -rf audioset; touch .bg_ok
fi

log "4/8 Готовые признаки (большой файл, несколько минут)"
wget -q -c https://huggingface.co/datasets/davidscripka/openwakeword_features/resolve/main/openwakeword_features_ACAV100M_2000_hrs_16bit.npy
wget -q -c https://huggingface.co/datasets/davidscripka/openwakeword_features/resolve/main/validation_set_features.npy

log "5/8 Русские голоса говорят «Джарвис»"
if [ ! -f .ru_${NAME}_ok ]; then
  mkdir -p voices out/$NAME/positive_train out/$NAME/positive_test out/$NAME/negative_train
  for v in denis/medium/ru_RU-denis-medium dmitri/medium/ru_RU-dmitri-medium irina/medium/ru_RU-irina-medium ruslan/medium/ru_RU-ruslan-medium; do
    b=$(basename $v)
    wget -q -c -O voices/$b.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/$v.onnx?download=true"
    wget -q -c -O voices/$b.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/$v.onnx.json?download=true"
  done
python - <<'PY'
import glob, uuid, sys, os
sys.path.insert(0, "/content/ww/shim")
N = os.environ["NAME"]
from piper_sample_generator.__main__ import generate_samples_onnx
from generate_samples import to16k
voices = sorted(glob.glob("voices/*.onnx"))
texts = ["Джарвис.", "Джарвис!", "Джарвис?", "Джарвис,", "Эй, Джарвис."]
jobs = [(f"out/{N}/positive_train", int(os.environ["NRU"]), texts), (f"out/{N}/positive_test", int(os.environ["NRUT"]), texts)]
if int(os.environ["NNEG"]):  # Russian words that sound close, so it learns NOT to wake on them
    neg = ["Дарвин.", "Джаз.", "Жарко.", "Харви.", "Марвин.", "Джинсы.", "Джордж.", "Сервис.", "Чарльз.", "Жора.", "Давай.", "Жарь.",
           "Джек.", "Травись.", "Арбуз.", "Джорджия.", "Ярвис.", "Жарвис нет.", "Джарвиса.", "Джарвису.", "Дарвиш.", "Барбос.", "Джокер."]
    neg = [t for t in neg if not t.startswith(("Ярвис", "Жарвис", "Джарвиса", "Джарвису"))]
    jobs.append((f"out/{N}/negative_train", int(os.environ["NNEG"]), neg))
for d, n, texts in jobs:
    generate_samples_onnx(texts, d, model=voices, max_samples=n,
                          length_scales=(0.8, 0.9, 1.0, 1.1, 1.25), noise_scales=(0.5, 0.667, 0.8), noise_scale_ws=(0.6, 0.8, 1.0),
                          file_names=[uuid.uuid4().hex + ".wav" for _ in range(n)])
    to16k(d)
print("готово")
PY
touch .ru_${NAME}_ok; fi

log "6/8 Настройки обучения"
python - <<'PY'
import yaml, os
N = os.environ["NAME"]
c = yaml.safe_load(open("openwakeword/examples/custom_model.yml"))
c.update({
  "model_name": N, "target_phrase": ["jarvis"],
  "custom_negative_phrases": ["jar", "service", "harvest", "travis", "jervis", "carvis", "marvis", "garbage", "java", "nervous"],
  "n_samples": int(os.environ["NS"]), "n_samples_val": int(os.environ["NSV"]), "tts_batch_size": 50,
  "augmentation_rounds": int(os.environ["AUG"]),
  "piper_sample_generator_path": "/content/ww/shim", "output_dir": "./out",
  "rir_paths": ["./mit_rirs"], "background_paths": ["./bg16k"], "background_paths_duplication_rate": [1],
  "false_positive_validation_data_path": "validation_set_features.npy",
  "feature_data_files": {"ACAV100M_sample": "openwakeword_features_ACAV100M_2000_hrs_16bit.npy"},
  "steps": int(os.environ["STEPS"]), "target_accuracy": 0.7, "target_recall": 0.5, "target_false_positives_per_hour": 0.2,
})
yaml.safe_dump(c, open(N + ".yaml", "w"), allow_unicode=True)
print(c["target_phrase"], c["n_samples"], c["steps"])
PY

TRAIN="python openwakeword/openwakeword/train.py --training_config $NAME.yaml"
log "7/8 Синтез голосов, аугментация и обучение (самая долгая часть)"
[ -f .gen_${NAME}_ok ] || { $TRAIN --generate_clips && touch .gen_${NAME}_ok; }
[ -f .aug_${NAME}_ok ] || { $TRAIN --augment_clips && touch .aug_${NAME}_ok; }
# train.py also tries its own onnx_tf conversion at the end and fails; the .onnx is already saved by then
# train.py crashes in its own onnx_tf conversion after saving the onnx; that is fine
if [ ! -f out/$NAME.onnx ]; then $TRAIN --train_model || echo "(конвертация train.py упала, это ожидаемо)"; fi
[ -f out/$NAME.onnx ] || { echo "!!! onnx не сохранён"; exit 1; }
ls -la out/$NAME.onnx
# Keep a copy on Google Drive (mounted in a cell before the run): the Colab VM can vanish
save() { if [ -d /content/drive/MyDrive ]; then mkdir -p /content/drive/MyDrive/jarvis-ww && cp "$@" /content/drive/MyDrive/jarvis-ww/ && echo "СОХРАНЕНО на Диск: $*"; else echo "(Диск не подключён, копия не сохранена)"; fi; }
save out/$NAME.onnx

log "8/8 Перевод в .tflite"
python - <<'PY'
import subprocess, glob, shutil, os
N = os.environ["NAME"]
import onnx
inp = onnx.load(f"out/{N}.onnx").graph.input[0].name
shutil.rmtree("tfl_"+N, ignore_errors=True)
# -kat keeps the input [1, 16, 96] as openWakeWord feeds it (otherwise onnx2tf makes it [1, 96, 16])
subprocess.run(["onnx2tf", "-i", f"out/{N}.onnx", "-o", "tfl_"+N, "-nuo", "-osd", "-kat", inp], check=False)
cand = sorted(glob.glob("tfl_"+N+"/*float32.tflite")) or sorted(glob.glob("tfl_"+N+"/*.tflite"))
if cand:
    shutil.copy(cand[0], f"out/{N}.tflite")
    import numpy as np, onnxruntime as ort
    from ai_edge_litert.interpreter import Interpreter
    x = np.random.rand(1, 16, 96).astype(np.float32)
    a = ort.InferenceSession(f"out/{N}.onnx").run(None, {ort.InferenceSession(f"out/{N}.onnx").get_inputs()[0].name: x})[0]
    it = Interpreter(model_path=f"out/{N}.tflite"); it.allocate_tensors()
    print("ВХОД tflite:", it.get_input_details()[0]["shape"])
    it.set_tensor(it.get_input_details()[0]["index"], x); it.invoke()
    b = it.get_tensor(it.get_output_details()[0]["index"])
    print("ПРОВЕРКА onnx vs tflite:", float(a.ravel()[0]), float(b.ravel()[0]))
print("ФАЙЛЫ:", os.listdir("out"))
PY
save out/$NAME.tflite
log "ГОТОВО: /content/ww/out/$NAME.tflite"
