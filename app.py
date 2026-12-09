#!/usr/bin/env python

import csv
import copy
import os
import sys
import time
import signal
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import itertools
from math import degrees
from pathlib import Path
from collections import Counter
from collections import deque

import cv2 as cv
import numpy as np

from utils import CvFpsCalc
from utils.utils import rotate_and_crop_rectangle
from model import PalmDetection
from model import HandLandmark
from model import KeyPointClassifier
from model import PointHistoryClassifier

# Minimum classifier confidence (0-1) required to accept a hand-sign
# classification at all -- both for the on-screen label and for the
# fist-snapshot trigger below. Raise this if weak/borderline guesses are
# triggering things they shouldn't; lower it if genuine gestures are being
# ignored. See keypoint_classifier.py for how this score is computed.
HAND_SIGN_CONFIDENCE_THRESHOLD = 0.85

# Closed-fist snapshot trigger settings.
HIT_WINDOW_SECONDS = 1.5      # gesture hits are counted inside this sliding window
HITS_REQUIRED = 3             # hits needed inside the window (tolerates flicker at low fps)
OK_CONFIDENCE_THRESHOLD = 0.75  # OK is harder to classify than a fist, so slightly lower
SIGNAL_ADDR = ("239.0.1.24", 1236)  # tiles listen here for the capture flash
HOLD_FRAMES_REQUIRED = 6      # consecutive frames the fist must be held before triggering
COOLDOWN_SECONDS = 3.0        # ignore new triggers for this long after a snapshot
class PreviewServer:
    """--preview_port N: serves the annotated video as MJPEG at http://<pi-ip>:N/
    so you can watch what the app sees from a browser on another computer.
    JPEGs are only encoded while someone is watching."""

    def __init__(self, port, width=640):
        self.jpg, self.clients, self.width = None, 0, width
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if not self.path.startswith('/stream'):
                    body = (b'<html><body style="margin:0;background:#111">'
                            b'<img src="/stream.mjpg" style="width:100%;max-width:900px">'
                            b'</body></html>')
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
                self.end_headers()
                outer.clients += 1
                try:
                    while True:
                        jpg = outer.jpg
                        if jpg:
                            self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '
                                             + str(len(jpg)).encode() + b'\r\n\r\n' + jpg + b'\r\n')
                        time.sleep(0.2)
                except OSError:
                    pass
                finally:
                    outer.clients -= 1

        self.server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        print(f"[preview] open http://<pi-ip>:{port}/ in a browser", flush=True)

    def update(self, frame):
        if self.clients <= 0:
            return
        h, w = frame.shape[:2]
        if w > self.width:
            frame = cv.resize(frame, (self.width, int(h * self.width / w)))
        ok, buf = cv.imencode('.jpg', frame, [cv.IMWRITE_JPEG_QUALITY, 70])
        if ok:
            self.jpg = buf.tobytes()


class Profiler:
    """--profile: prints average ms spent per pipeline stage."""
    def __init__(self, enabled):
        self.enabled, self.acc, self.n, self.t = enabled, {}, 0, 0.0
    def start(self):
        if self.enabled:
            self.t = time.perf_counter()
    def mark(self, name):
        if self.enabled:
            now = time.perf_counter()
            self.acc[name] = self.acc.get(name, 0.0) + (now - self.t)
            self.t = now
    def end(self):
        if not self.enabled:
            return
        self.mark('rest')
        self.n += 1
        if self.n % 60 == 0:
            total = sum(self.acc.values()) / self.n * 1000
            parts = "  ".join(f"{k}={v / self.n * 1000:.0f}ms" for k, v in self.acc.items())
            print(f"[profile] {1000 / total:.1f} fps | {parts}", flush=True)
            self.acc, self.n = {}, 0


class LatestFrameReader:
    """Reads the source continuously in a background thread and keeps only the
    newest frame, so a slow main loop never builds up a backlog (lag)."""

    def __init__(self, cap, open_fn):
        import threading
        self.cap, self.open_fn = cap, open_fn
        self.cond = threading.Condition()
        self.frame, self.seq, self.running = None, 0, True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        fails = 0
        while self.running:
            ok, frame = self.cap.read() if self.cap.isOpened() else (False, None)
            if ok:
                fails = 0
                with self.cond:
                    self.frame, self.seq = frame, self.seq + 1
                    self.cond.notify_all()
                continue
            fails += 1
            if self.cap.isOpened() and fails < 20:
                # A few failed reads are normal right after joining a stream
                # mid-GOP (decoder waits for the next keyframe). Keep waiting.
                time.sleep(0.05)
                continue
            print(f"[warn] no frame after {fails} tries; reopening source...", flush=True)
            fails = 0
            self.cap.release()
            time.sleep(2.0)
            if self.running:
                self.cap = self.open_fn()

    def get(self, last_seq, timeout=2.0):
        """Newest frame newer than last_seq, or None on timeout."""
        with self.cond:
            if not self.cond.wait_for(lambda: self.seq != last_seq, timeout):
                return None
            return self.frame, self.seq

    def stop(self):
        self.running = False
        self.thread.join(timeout=3)
        self.cap.release()


OUTPUT_DIR = Path(__file__).resolve().parent / "snapshots"  # absolute: safe under systemd


def get_args():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        '-d',
        '--device',
        type=int,
        default=0,
    )
    parser.add_argument(
        '-im',
        '--image',
        type=str,
        default='',
    )
    parser.add_argument(
        '-wi',
        '--width',
        help='cap width',
        type=int,
        default=640,
    )
    parser.add_argument(
        '-he',
        '--height',
        help='cap height',
        type=int,
        default=480,
    )
    parser.add_argument(
        '-mdc',
        '--min_detection_confidence',
        help='min_detection_confidence',
        type=float,
        default=0.6,
    )
    parser.add_argument(
        '-dif',
        '--disable_image_flip',
        help='disable image flip',
        action='store_true',
    )
    parser.add_argument(
        '-su',
        '--stream_url',
        type=str,
        default='',
        help='UDP stream URL (e.g. udp://@:1234 for broadcast, or '
             'udp://239.0.1.23:1234 for multicast). If set, overrides '
             '--device and reads from this network stream instead of a '
             'local camera.',
    )
    parser.add_argument(
        '--skip',
        type=int,
        default=0,
        help='Deprecated, no effect (a background reader now always uses the newest frame).',
    )
    parser.add_argument('--ort_threads', type=int, default=0,
                        help='Limit ONNX Runtime threads per model (0 = library default). '
                             'Try 2 or 3 if palm= in --profile is slow.')
    parser.add_argument('--rearm', type=float, default=2.5,
                        help='After a snapshot, the gesture must disappear for this many '
                             'seconds before another can fire (0 = off: re-fire every cooldown).')
    parser.add_argument('--preview_port', type=int, default=0,
                        help='Serve a live annotated preview at http://<pi-ip>:PORT/ (works headless).')
    parser.add_argument('--max_fps', type=float, default=0,
                        help='Cap processing rate (0 = unlimited). Lower = cooler Pi.')
    parser.add_argument('--profile', action='store_true',
                        help='Print per-stage timing (ms) every 60 frames.')
    parser.add_argument('--log_scores', action='store_true',
                        help='Print the classifier label/confidence for each hand (tuning).')
    parser.add_argument('--ok_threshold', type=float, default=OK_CONFIDENCE_THRESHOLD)
    parser.add_argument('--close_threshold', type=float, default=HAND_SIGN_CONFIDENCE_THRESHOLD)
    parser.add_argument('--hits', type=int, default=HITS_REQUIRED,
                        help='Gesture hits needed inside --window seconds.')
    parser.add_argument('--window', type=float, default=HIT_WINDOW_SECONDS)
    parser.add_argument(
        '--headless',
        action='store_true',
        help='No window, no keyboard, no output.mp4. Use for unattended / systemd runs.',
    )
    parser.add_argument(
        '--output_dir',
        type=str,
        default='',
        help='Where to save snapshots (default: <app dir>/snapshots).',
    )

    args = parser.parse_args()

    return args


def main():
    # 引数解析 #################################################################
    args = get_args()

    if not args.image:
        cap_device = args.device
    else:
        cap_device = args.image
    cap_width = args.width
    cap_height = args.height
    min_detection_confidence = args.min_detection_confidence

    lines_hand = [
        [0,1],[1,2],[2,3],[3,4],
        [0,5],[5,6],[6,7],[7,8],
        [5,9],[9,10],[10,11],[11,12],
        [9,13],[13,14],[14,15],[15,16],
        [13,17],[17,18],[18,19],[19,20],[0,17],
    ]

    if args.ort_threads > 0:
        import onnxruntime as _ort
        _orig_so = _ort.SessionOptions
        def _limited_so(*a, **k):
            so = _orig_so(*a, **k)
            so.intra_op_num_threads = args.ort_threads
            so.inter_op_num_threads = 1
            so.add_session_config_entry('session.intra_op.allow_spinning', '0')
            return so
        _ort.SessionOptions = _limited_so
        print(f"[info] ONNX Runtime limited to {args.ort_threads} thread(s) per model", flush=True)

    # Camera setup ###########################################################
    def open_capture():
        if args.stream_url:
            c = cv.VideoCapture(args.stream_url, cv.CAP_FFMPEG)
        else:
            c = cv.VideoCapture(cap_device)
            c.set(cv.CAP_PROP_FRAME_WIDTH, cap_width)
            c.set(cv.CAP_PROP_FRAME_HEIGHT, cap_height)
        return c

    cap = open_capture()
    if not cap.isOpened() and not (args.headless and args.stream_url):
        raise RuntimeError(
            f"Could not open {args.stream_url or 'camera'}. "
            "Is rpicam-vid/ffmpeg currently broadcasting?"
        )
    reader = LatestFrameReader(cap, open_capture)
    last_seq = 0

    # Clean shutdown on SIGTERM (systemd stop)
    stop_requested = {'v': False}
    def _stop(*_):
        stop_requested['v'] = True
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    # モデルロード #############################################################
    palm_detection = PalmDetection(score_threshold=min_detection_confidence)
    hand_landmark = HandLandmark()

    keypoint_classifier = KeyPointClassifier()
    point_history_classifier = PointHistoryClassifier()

    # ラベル読み込み ###########################################################
    with open(
        'model/keypoint_classifier/keypoint_classifier_label.csv',
        encoding='utf-8-sig',
    ) as f:
        keypoint_classifier_labels = csv.reader(f)
        keypoint_classifier_labels = [
            row[0] for row in keypoint_classifier_labels
        ]
    with open(
        'model/point_history_classifier/point_history_classifier_label.csv',
        encoding='utf-8-sig',
    ) as f:
        point_history_classifier_labels = csv.reader(f)
        point_history_classifier_labels = [
            row[0] for row in point_history_classifier_labels
        ]

    # 拳(Close)・OKサイン スナップショットトリガー用セットアップ #####################
    global OUTPUT_DIR
    if args.output_dir:
        OUTPUT_DIR = Path(args.output_dir).resolve()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    close_label_id = (
        keypoint_classifier_labels.index("Close")
        if "Close" in keypoint_classifier_labels
        else None
    )
    ok_label_id = (
        keypoint_classifier_labels.index("OK")
        if "OK" in keypoint_classifier_labels
        else None
    )
    last_saved = '-'
    armed = True
    last_gesture_seen = 0.0
    close_hits = deque()
    ok_hits = deque()
    close_last_trigger_time = 0.0
    ok_last_trigger_time = 0.0
    prof = Profiler(args.profile)
    preview = PreviewServer(args.preview_port) if args.preview_port else None
    sig_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sig_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
    def notify(kind):
        try:
            sig_sock.sendto(kind.encode(), SIGNAL_ADDR)
        except OSError as e:
            print(f'[warn] capture signal not sent: {e}', flush=True)

    # FPS計測モジュール ########################################################
    cvFpsCalc = CvFpsCalc(buffer_len=10)

    # 座標履歴 ################################################################
    history_length = 16
    # point_history = deque(maxlen=history_length)
    point_history = {}
    pre_point_history = {}

    # フィンガージェスチャー履歴 #################################################
    gesture_history_length = 10
    finger_gesture_history = {}

    # 手のひらトラッキング用手のひら中心座標最新履歴 #################################
    # {
    #   int(trackid1): [cx, cy],
    #   int(trackid2): [cx, cy],
    #   int(trackid3): [cx, cy],
    #     :
    # }
    palm_trackid_cxcy = {}

    #  #######################################################################
    mode = 0
    wh_ratio = cap_width / cap_height

    auto = False
    prev_number = -1
    image = None
    fail_count = 0
    last_iter = time.perf_counter()

    while True:
        if args.max_fps > 0:
            min_dt = 1.0 / args.max_fps
            dt = time.perf_counter() - last_iter
            if dt < min_dt:
                time.sleep(min_dt - dt)
            last_iter = time.perf_counter()
        fps = cvFpsCalc.get()
        prof.start()

        # キー処理(ESC：終了) #################################################
        if stop_requested['v']:
            break
        key = -1 if args.headless else cv.waitKey(1)
        if key == 27:  # ESC
            break
        number, mode, auto, prev_number = select_mode(key, mode, auto, prev_number)

        # カメラキャプチャ #####################################################
        got = reader.get(last_seq, timeout=2.0)
        if got is None:
            continue   # no new frame yet (stream down?) - reader is reconnecting
        image, last_seq = got
        prof.mark('wait')
        image = image.copy()
        cap_height, cap_width = image.shape[:2]   # use real frame size
        wh_ratio = cap_width / cap_height
        image = image if args.disable_image_flip else cv.flip(image, 1) # ミラー表示
        debug_image = copy.deepcopy(image)

        # 検出実施 #############################################################

        # ============================================================= PalmDetection
        # ハンドディテクション - シングルバッチ処理
        prof.mark('prep')
        hands = palm_detection(image)
        prof.mark('palm')
        # hand: sqn_rr_size, rotation, sqn_rr_center_x, sqn_rr_center_y

        rects = []
        not_rotate_rects = []
        rects_tuple = None
        cropted_rotated_hands_images = []

        # 手の検出件数がゼロになったらトラッキング用手のひら中心座標最新履歴を初期化
        if len(hands) == 0:
            palm_trackid_cxcy = {}
        # トラッキング用手のひら中心座標最新履歴とバウンディングボックスの検出順序紐づけリスト
        palm_trackid_box_x1y1s = {}

        if len(hands) > 0:
            for hand in hands:
                # hand: sqn_rr_size, rotation, sqn_rr_center_x, sqn_rr_center_y
                sqn_rr_size = hand[0]
                rotation = hand[1]
                sqn_rr_center_x = hand[2]
                sqn_rr_center_y = hand[3]

                cx = int(sqn_rr_center_x * cap_width)
                cy = int(sqn_rr_center_y * cap_height)
                xmin = int((sqn_rr_center_x - (sqn_rr_size / 2)) * cap_width)
                xmax = int((sqn_rr_center_x + (sqn_rr_size / 2)) * cap_width)
                ymin = int((sqn_rr_center_y - (sqn_rr_size * wh_ratio / 2)) * cap_height)
                ymax = int((sqn_rr_center_y + (sqn_rr_size * wh_ratio / 2)) * cap_height)
                xmin = max(0, xmin)
                xmax = min(cap_width, xmax)
                ymin = max(0, ymin)
                ymax = min(cap_height, ymax)
                degree = degrees(rotation)
                # [boxcount, cx, cy, width, height, degree]
                rects.append([cx, cy, (xmax-xmin), (ymax-ymin), degree])

            rects = np.asarray(rects, dtype=np.float32)

            # 回転角度をゼロ度に補正した手のひら画像の取得
            cropted_rotated_hands_images = rotate_and_crop_rectangle(
                image=image,
                rects_tmp=rects,
                operation_when_cropping_out_of_range='padding',
            )

            # Debug ===============================================================
            for rect in rects:
                # 回転考慮の領域の描画, 赤色の枠
                rects_tuple = ((rect[0], rect[1]), (rect[2], rect[3]), rect[4])
                box = cv.boxPoints(rects_tuple).astype(np.intp)
                cv.drawContours(debug_image, [box], 0,(0,0,255), 2, cv.LINE_AA)

                # 回転非考慮の領域の描画, オレンジ色の枠
                rcx = int(rect[0])
                rcy = int(rect[1])
                half_w = int(rect[2] // 2)
                half_h = int(rect[3] // 2)
                x1 = rcx - half_w
                y1 = rcy - half_h
                x2 = rcx + half_w
                y2 = rcy + half_h
                text_x = max(x1, 10)
                text_x = min(text_x, cap_width-120)
                text_y = max(y1-15, 45)
                text_y = min(text_y, cap_height-20)
                # [boxcount, rcx, rcy, x1, y1, x2, y2, height, degree]
                not_rotate_rects.append([rcx, rcy, x1, y1, x2, y2, 0])
                # 検出枠のサイズ WxH
                cv.putText(
                    debug_image,
                    f'{y2-y1}x{x2-x1}',
                    (text_x, text_y),
                    cv.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (0,0,0),
                    2,
                    cv.LINE_AA,
                )
                cv.putText(
                    debug_image,
                    f'{y2-y1}x{x2-x1}',
                    (text_x, text_y),
                    cv.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (59,255,255),
                    1,
                    cv.LINE_AA,
                )
                # 検出枠の描画
                cv.rectangle(
                    debug_image,
                    (x1,y1),
                    (x2,y2),
                    (0,128,255),
                    2,
                    cv.LINE_AA,
                )
                # 検出領域の中心座標描画
                cv.circle(
                    debug_image,
                    (rcx, rcy),
                    3,
                    (0, 255, 255),
                    -1,
                )
                """
                手のひらトラッキング用手のひら中心座標最新履歴の保存
                    1. 過去履歴の中から基準点との距離が一番近い中心座標を抽出
                    2. 距離が100pxより離れている場合は新たな手のひらと認識させる
                    3. 距離が100px以下の場合は該当のtrackidを割り当てて過去履歴の中心座標を上書きする
                """
                # 1. 過去履歴の中から基準点との距離が一番近い中心座標を抽出
                base_point = np.asarray(
                    [rcx, rcy],
                    dtype=np.float32,
                )
                points = np.asarray(
                    list(palm_trackid_cxcy.values()),
                    dtype=np.float32,
                )
                if len(points) > 0:
                    # 最近傍点探索
                    diff_val = points - base_point
                    all_points_distance = np.linalg.norm(diff_val, axis=1)
                    nearest_trackid = np.argmin(all_points_distance)
                    nearest_distance = all_points_distance[nearest_trackid]
                    new_trackid = int(nearest_trackid) + 1
                    # 2. 距離が100pxより離れている場合は新たな手のひらと認識させる
                    # 3. 距離が100px以下の場合は該当のtrackidを割り当てて過去履歴の中心座標を上書きする
                    if nearest_distance > 100:
                        # 現状のtrackid最大値+1を新規trackidとして生成
                        new_trackid = next(iter(reversed(palm_trackid_cxcy))) + 1
                else:
                    # trackid初期値
                    new_trackid = 1

                # 手のひらトラッキング用手のひら中心座標最新履歴の最新座標を更新 または 新規追加
                palm_trackid_cxcy[new_trackid] = [rcx, rcy]
                # バウンディングボックスの検出順序とtrackidの順序を整合
                # box_x1y1x2y2_palm_trackids.append([x1, y1, x2, y2, new_trackid])
                palm_trackid_box_x1y1s[new_trackid] = [x1, y1]
                # Debug ===============================================================

        # ============================================================= HandLandmark
        if len(cropted_rotated_hands_images) > 0:

            # Inference HandLandmark - バッチ処理
            hand_landmarks, rotated_image_size_leftrights = hand_landmark(
                images=cropted_rotated_hands_images,
                rects=rects,
            )
            prof.mark('landmark')

            if len(hand_landmarks) > 0:
                # Draw
                pre_processed_landmarks = []
                pre_processed_point_histories = []
                for (trackid, x1y1), landmark, rotated_image_size_leftright, not_rotate_rect in \
                    zip(palm_trackid_box_x1y1s.items(), hand_landmarks, rotated_image_size_leftrights, not_rotate_rects):

                    x1, y1 = x1y1
                    rotated_image_width, _, left_hand_0_or_right_hand_1 = rotated_image_size_leftright
                    thick_coef = rotated_image_width / 400
                    lines = np.asarray(
                        [
                            np.array([landmark[point] for point in line]).astype(np.int32) for line in lines_hand
                        ]
                    )
                    radius = int(1+thick_coef*5)
                    cv.polylines(
                        debug_image,
                        lines,
                        False,
                        (255, 0, 0),
                        int(radius),
                        cv.LINE_AA,
                    )
                    _ = [cv.circle(debug_image, (int(x), int(y)), radius, (0,128,255), -1) for x,y in landmark[:,:2]]
                    left_hand_0_or_right_hand_1 = left_hand_0_or_right_hand_1 if args.disable_image_flip else (1 - left_hand_0_or_right_hand_1)
                    handedness = 'Left ' if left_hand_0_or_right_hand_1 == 0 else 'Right'
                    _, _, x1, y1, _, _, _ = not_rotate_rect
                    text_x = max(x1, 10)
                    text_x = min(text_x, cap_width-120)
                    text_y = max(y1-70, 20)
                    text_y = min(text_y, cap_height-70)
                    cv.putText(
                        debug_image,
                        f'trackid:{trackid} {handedness}',
                        (text_x, text_y),
                        cv.FONT_HERSHEY_SIMPLEX,
                        0.8,
                        (0,0,0),
                        2,
                        cv.LINE_AA,
                    )
                    cv.putText(
                        debug_image,
                        f'trackid:{trackid} {handedness}',
                        (text_x, text_y),
                        cv.FONT_HERSHEY_SIMPLEX,
                        0.8,
                        (59,255,255),
                        1,
                        cv.LINE_AA,
                    )

                    # 相対座標・正規化座標への変換
                    """
                    pre_processed_landmark: np.ndarray [42], [x,y]x21
                    """
                    pre_processed_landmark = pre_process_landmark(
                        landmark,
                    )
                    pre_processed_landmarks.append(pre_processed_landmark)

                """
                point_history: dict
                {
                    int(trackid1): [[x, y],[x, y],[x, y],[x, y], ...],
                    int(trackid2): [[x, y],[x, y], ...],
                    int(trackid3): [[x, y],[x, y],[x, y], ...],
                        :
                }
                    ↓
                pre_processed_point_histories: List
                [
                    [rx, ry, rx, ry, rx, ry, rx, ry, ...],
                    [rx, ry, rx, ry, ...],
                    [rx, ry, rx, ry, rx, ry, ...],
                        :
                ]
                """
                # 人差し指軌跡を相対座標へ変換
                pre_processed_point_histories = pre_process_point_history(
                    image_width=debug_image.shape[1],
                    image_height=debug_image.shape[0],
                    point_history=point_history,
                )

                # 学習データ保存
                logging_csv(
                    number,
                    mode,
                    trackid,
                    pre_processed_landmark,
                    pre_processed_point_histories,
                )

                # ハンドサイン分類 - バッチ処理
                hand_sign_ids, hand_sign_confidences = keypoint_classifier(
                    np.asarray(pre_processed_landmarks, dtype=np.float32)
                )
                prof.mark('classify')
                fist_seen_this_frame = False
                ok_seen_this_frame = False
                for (trackid, x1y1), landmark, hand_sign_id, hand_sign_confidence in zip(
                    palm_trackid_box_x1y1s.items(), hand_landmarks, hand_sign_ids, hand_sign_confidences
                ):
                    x1, y1 = x1y1
                    point_history.setdefault(trackid, deque(maxlen=history_length))
                    if hand_sign_id == 2:  # 指差しサイン
                        point_history[trackid].append(list(landmark[8])) # 人差指座標
                    else:
                        point_history[trackid].append([0, 0])
                    if args.log_scores:
                        print(f"[score] {keypoint_classifier_labels[hand_sign_id] if 0 <= hand_sign_id < len(keypoint_classifier_labels) else hand_sign_id} {float(hand_sign_confidence):.2f}", flush=True)
                    thr = args.ok_threshold if (ok_label_id is not None and hand_sign_id == ok_label_id) else args.close_threshold
                    confident = hand_sign_confidence >= thr
                    hand_sign_text = (
                        keypoint_classifier_labels[hand_sign_id]
                        if 0 <= hand_sign_id < len(keypoint_classifier_labels) and confident
                        else ""
                    )
                    if close_label_id is not None and hand_sign_id == close_label_id and confident:
                        fist_seen_this_frame = True
                    if ok_label_id is not None and hand_sign_id == ok_label_id and confident:
                        ok_seen_this_frame = True
                    xs = landmark[:, 0]
                    ys = landmark[:, 1]
                    brect = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
                    debug_image = draw_info_text(
                        debug_image,
                        brect,
                        "Hand",
                        hand_sign_text,
                        "",
                    )

                # Gesture trigger: N hits inside a sliding time window ##########
                now = time.time()
                for hits, seen in ((close_hits, fist_seen_this_frame), (ok_hits, ok_seen_this_frame)):
                    if seen:
                        hits.append(now)
                    while hits and now - hits[0] > args.window:
                        hits.popleft()

                if fist_seen_this_frame or ok_seen_this_frame:
                    if args.rearm <= 0 or (now - last_gesture_seen) > args.rearm:
                        armed = True          # gesture was gone for a while: fresh gesture
                    last_gesture_seen = now

                close_in_cooldown = (now - close_last_trigger_time) < COOLDOWN_SECONDS
                ok_in_cooldown = (now - ok_last_trigger_time) < COOLDOWN_SECONDS
                if armed and len(close_hits) >= args.hits and not close_in_cooldown and not ok_in_cooldown:
                    filename = OUTPUT_DIR / f"snapshot_close_{int(now)}.png"
                    if cv.imwrite(str(filename), image):
                        print(f"Closed fist detected -> saved {filename}", flush=True)
                        last_saved = filename.name
                    else:
                        print(f"[ERROR] could not write {filename} (disk full? folder not writable?)", flush=True)
                    notify("SNAP")
                    close_last_trigger_time = ok_last_trigger_time = now
                    close_hits.clear(); ok_hits.clear()
                    armed = args.rearm <= 0
                elif armed and len(ok_hits) >= args.hits and not ok_in_cooldown and not close_in_cooldown:
                    filename = OUTPUT_DIR / f"snapshot_ok_{int(now)}.png"
                    if cv.imwrite(str(filename), image):
                        print(f"OK sign detected -> saved {filename}", flush=True)
                        last_saved = filename.name
                    else:
                        print(f"[ERROR] could not write {filename} (disk full? folder not writable?)", flush=True)
                    notify("SNAP")
                    close_last_trigger_time = ok_last_trigger_time = now
                    close_hits.clear(); ok_hits.clear()
                    armed = args.rearm <= 0

                """
                人差し指の軌跡が表示上に残り続けるのを割けるため
                トラッキング対象外になった(画角から外れた)手のひらがある場合は人差指XY座標の履歴をクリアする
                今回の全ての軌跡座標と前回の全ての軌跡座標が完全に一致したtrackidの履歴情報は変化なしと断定して履歴から削除する
                point_history: 最新の軌跡16点
                pre_point_history: 前回の軌跡16点
                """
                if len(pre_point_history) > 0:
                    temp_point_history = copy.deepcopy(point_history)
                    for track_id, points in temp_point_history.items():
                        if track_id in pre_point_history:
                            pre_points = pre_point_history[track_id]
                            if points == pre_points:
                                _ = point_history.pop(track_id, None)
                pre_point_history = copy.deepcopy(point_history)

                # フィンガージェスチャー分類 - バッチ処理
                finger_gesture_ids = None
                temp_trackid_x1y1s = {}
                temp_pre_processed_point_history = []
                for (trackid, x1y1), pre_processed_point_history in zip(palm_trackid_box_x1y1s.items(), pre_processed_point_histories):
                    point_history_len = len(pre_processed_point_history)
                    if point_history_len > 0 and point_history_len % (history_length * 2) == 0:
                        temp_trackid_x1y1s[trackid] = x1y1
                        temp_pre_processed_point_history.append(pre_processed_point_history)
                if len(temp_pre_processed_point_history) > 0:
                    finger_gesture_ids = point_history_classifier(
                        temp_pre_processed_point_history,
                    )

                # 直近検出の中で最多のジェスチャーIDを算出
                if finger_gesture_ids is not None:
                    for (trackid, x1y1), finger_gesture_id in zip(temp_trackid_x1y1s.items(), finger_gesture_ids):
                        x1, y1 = x1y1
                        trackid_str = str(trackid)
                        finger_gesture_history.setdefault(trackid_str, deque(maxlen=gesture_history_length))
                        finger_gesture_history[trackid_str].append(int(finger_gesture_id))
                        most_common_fg_id = Counter(finger_gesture_history[trackid_str]).most_common()
                        text_x = max(x1, 10)
                        text_x = min(text_x, cap_width-120)
                        text_y = max(y1-45, 20)
                        text_y = min(text_y, cap_height-45)
                        classifier_label = point_history_classifier_labels[most_common_fg_id[0][0]]
                        # print(f'trackid: {trackid} [x1,y1]: [{x1},{y1}] finger_gesture_id: {classifier_label}')
                        cv.putText(
                            debug_image,
                            f'{classifier_label}',
                            (text_x, text_y),
                            cv.FONT_HERSHEY_SIMPLEX,
                            0.8,
                            (0,0,0),
                            2,
                            cv.LINE_AA,
                        )
                        cv.putText(
                            debug_image,
                            f'{classifier_label}',
                            (text_x, text_y),
                            cv.FONT_HERSHEY_SIMPLEX,
                            0.8,
                            (59,255,255),
                            1,
                            cv.LINE_AA,
                        )

            else:
                point_history = {}

        else:
            point_history = {}

        debug_image = draw_point_history(debug_image, point_history)
        debug_image = draw_info(debug_image, fps, mode, number, auto)

        # 画面反映 #############################################################
        # Trigger-state overlay (shows in the preview): how close are we to firing?
        _t = time.time()
        _n_ok = sum(1 for t in ok_hits if _t - t <= args.window)
        _n_cl = sum(1 for t in close_hits if _t - t <= args.window)
        _cd = COOLDOWN_SECONDS - (_t - max(close_last_trigger_time, ok_last_trigger_time))
        _status = (f"OK {_n_ok}/{args.hits}  FIST {_n_cl}/{args.hits}  "
                   + (f"COOLDOWN {_cd:.0f}s" if _cd > 0 else ("ready" if armed else "lower hand to re-arm"))
                   + f"  last: {last_saved}")
        cv.putText(debug_image, _status, (10, cap_height - 10),
                   cv.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4, cv.LINE_AA)
        cv.putText(debug_image, _status, (10, cap_height - 10),
                   cv.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv.LINE_AA)
        if not args.headless:
            cv.imshow('Hand Gesture Recognition', debug_image)
        if preview:
            preview.update(debug_image)
        prof.end()

    if cap:
        reader.stop()
    if not args.headless:
        cv.destroyAllWindows()


def select_mode(key, mode, auto=False, prev_number=-1):
    number = -1
    if 48 <= key <= 57:  # 0 ~ 9
        number = key - 48
        prev_number = number
    if key == 110:  # n
        mode = 0
    if key == 107:  # k
        mode = 1
    if key == 104:  # h
        mode = 2
    if key == 97:   # a
        auto = not auto
    if auto == True:
        if prev_number != -1:
            number = prev_number
    else:
        prev_number = -1

    return number, mode, auto, prev_number


def pre_process_landmark(landmark_list):
    if len(landmark_list) == 0:
        return []

    temp_landmark_list = copy.deepcopy(landmark_list)
    # 相対座標に変換
    base_x, base_y = temp_landmark_list[0][0], temp_landmark_list[0][1]
    temp_landmark_list = [
        [temp_landmark[0] - base_x, temp_landmark[1] - base_y] for temp_landmark in temp_landmark_list
    ]
    # 1次元リストに変換
    temp_landmark_list = list(
        itertools.chain.from_iterable(temp_landmark_list)
    )
    # 正規化
    max_value = max(list(map(abs, temp_landmark_list)))

    def normalize_(n):
        return n / max_value

    temp_landmark_list = list(map(normalize_, temp_landmark_list))
    return temp_landmark_list


def pre_process_point_history(
    image_width: int,
    image_height: int,
    point_history: dict,
):
    """pre_process_point_history

    Parameters
    ----------
    image_width: int
        Input image width

    image_height: int
        Input image height

    point_history: dict
        Index finger XY coordinate history per trackid (detected palm)
        {
            int(trackid1): [[x, y],[x, y],[x, y],[x, y], ...],
            int(trackid2): [[x, y],[x, y], ...],
            int(trackid3): [[x, y],[x, y],[x, y], ...],
                :
        }

    Returns
    -------
    relative_coordinate_list_by_trackid: List
        [
            [rx, ry, rx, ry, rx, ry, rx, ry, ...],
            [rx, ry, rx, ry, ...],
            [rx, ry, rx, ry, rx, ry, ...],
                :
        ]
    """
    if len(point_history) == 0:
        return []

    temp_point_history = copy.deepcopy(point_history)
    relative_coordinate_list_by_trackid = []

    # trackidごとに相対座標へ変換
    for trackid, points in temp_point_history.items():
        base_x, base_y = points[0][0], points[0][1]
        relative_coordinate_list = [
            [
                (point[0] - base_x) / image_width,
                (point[1] - base_y) / image_height,
            ] for point in points
        ]
        # 1次元リストに変換
        relative_coordinate_list_1d = list(
            itertools.chain.from_iterable(relative_coordinate_list)
        )
        relative_coordinate_list_by_trackid.append(relative_coordinate_list_1d)
    return relative_coordinate_list_by_trackid


def logging_csv(number, mode, trackid, landmark_list, point_histories):
    if mode == 0:
        pass
    if mode == 1 and (0 <= number <= 9):
        csv_path = 'model/keypoint_classifier/keypoint.csv'
        with open(csv_path, 'a', newline="") as f:
            writer = csv.writer(f)
            writer.writerow([number, trackid, *landmark_list])
    if mode == 2 and (0 <= number <= 9):
        csv_path = 'model/point_history_classifier/point_history.csv'
        with open(csv_path, 'a', newline="") as f:
            writer = csv.writer(f)
            for point_history in point_histories:
                writer.writerow([number, trackid, *point_history])


def draw_info_text(
    image,
    brect,
    handedness,
    hand_sign_text,
    finger_gesture_text
):
    info_text = handedness
    if hand_sign_text != "":
        info_text = f'{handedness}:{hand_sign_text}'
    cv.putText(
        image,
        info_text,
        (brect[0] + 5, brect[1] - 4),
        cv.FONT_HERSHEY_SIMPLEX,
        0.6,
        (255, 255, 255),
        1,
        cv.LINE_AA,
    )

    if finger_gesture_text != "":
        cv.putText(
            image,
            f'Finger Gesture:{finger_gesture_text}',
            (10, 60),
            cv.FONT_HERSHEY_SIMPLEX,
            1.0,
            (0, 0, 0),
            4,
            cv.LINE_AA,
        )
        cv.putText(
            image,
            f'Finger Gesture:{finger_gesture_text}',
            (10, 60),
            cv.FONT_HERSHEY_SIMPLEX,
            1.0,
            (255, 255, 255),
            2,
            cv.LINE_AA,
        )

    return image


def draw_point_history(image, point_history):
    _ = [
        cv.circle(image, (point[0], point[1]), 1 + int(index / 2), (152, 251, 152), 2) \
            for trackid, points in point_history.items() \
                for index, point in enumerate(points) if point[0] != 0 and point[1] != 0
    ]
    return image


def draw_info(image, fps, mode, number, auto):
    cv.putText(
        image,
        f'FPS:{str(fps)}',
        (10, 30),
        cv.FONT_HERSHEY_SIMPLEX,
        1.0,
        (0, 0, 0),
        4,
        cv.LINE_AA,
    )
    cv.putText(
        image,
        f'FPS:{str(fps)}',
        (10, 30),
        cv.FONT_HERSHEY_SIMPLEX,
        1.0,
        (255, 255, 255),
        2,
        cv.LINE_AA,
    )

    mode_string = ['Logging Key Point', 'Logging Point History']
    if 1 <= mode <= 2:
        cv.putText(
            image,
            f'MODE:{mode_string[mode - 1]}',
            (10, 90),
            cv.FONT_HERSHEY_SIMPLEX,
            0.6,
            (255, 255, 255),
            1,
            cv.LINE_AA,
        )
        if 0 <= number <= 9:
            cv.putText(
                image,
                f'NUM:{str(number)}',
                (10, 110),
                cv.FONT_HERSHEY_SIMPLEX,
                0.6,
                (255, 255, 255),
                1,
                cv.LINE_AA,
            )
    cv.putText(
        image,
        f'AUTO:{str(auto)}',
        (10, 130),
        cv.FONT_HERSHEY_SIMPLEX,
        0.6,
        (255, 255, 255),
        1,
        cv.LINE_AA,
    )
    return image


if __name__ == '__main__':
    main()
