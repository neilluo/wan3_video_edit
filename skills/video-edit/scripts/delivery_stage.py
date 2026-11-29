"""Delivery stage: audio restore / video download only."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from contracts import VideoEditError
import state


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


def _read(path, default=None):
    try:
        return state._read_json(str(Path(path).parent), Path(path).name)
    except VideoEditError as error:
        if error.code == 'NOT_FOUND':
            return default
        raise


class DeliveryService:
    """Audio/video delivery only; no submission, no model calls."""

    def __init__(self, store, engine, journal):
        self.store = store
        self.engine = engine
        self.journal = journal

    @staticmethod
    def _stream_packets(path, kind):
        import av as _av
        h = hashlib.sha256()
        count = 0
        with _av.open(str(path), options={'protocol_whitelist': 'file,pipe'}) as container:
            stream = next((s for s in container.streams if s.type == kind), None)
            if stream is None:
                return None
            for packet in container.demux(stream):
                if packet.size == 0:
                    continue
                data = bytes(packet)
                h.update(len(data).to_bytes(4, 'big'))
                h.update(data)
                count += 1
        if count == 0:
            return None
        return {'sha256': h.hexdigest(), 'packet_count': count}

    def run(self, manifest, config):
        from media import probe as _probe

        store = self.store
        raw_asset = manifest['assets'].get('raw')
        source_asset = manifest['assets']['source']
        if not raw_asset:
            _fail('RAW_REQUIRED')
        raw_path = store.task / raw_asset['path']
        source_path = store.task / source_asset['path']
        if not raw_path.is_file():
            _fail('ARTIFACT_MISMATCH')
        if state.hash_file(str(raw_path)) != raw_asset['sha256']:
            _fail('ARTIFACT_MISMATCH')

        use_wan_audio = config['wan']['audio']
        audio_mode = 'wan' if use_wan_audio else 'restore_source'
        config_fingerprint = state.fingerprint({'wan_audio': use_wan_audio,
                                                'raw_sha256': raw_asset['sha256'],
                                                'source_sha256': source_asset['sha256']})

        delivery_dir = store.task / 'delivery'
        final_path = delivery_dir / 'final.mp4'
        receipt_path = store.task / 'v2' / 'delivery-receipt.json'
        existing_receipt = _read(receipt_path)

        if existing_receipt is not None:
            if (existing_receipt.get('task_id') == store.state['task_id']
                    and existing_receipt.get('audio_mode') == audio_mode
                    and existing_receipt.get('raw_sha256') == raw_asset['sha256']
                    and existing_receipt.get('source_sha256') == source_asset.get('sha256')
                    and existing_receipt.get('config_fingerprint') == config_fingerprint):
                if use_wan_audio:
                    cached_video = str(raw_path)
                elif final_path.is_file() and state.hash_file(str(final_path)) == existing_receipt.get('final_sha256'):
                    cached_video = str(final_path)
                    store.bind(final_path)
                else:
                    _fail('DELIVERY_RECONCILIATION_REQUIRED')
                store.set_phase('DELIVERED')
                return {'completed': True, 'phase': 'DELIVERED', 'technical_status': 'CHECKS_PASSED',
                        'visual_status': 'NOT_REVIEWED', 'acceptance': 'PENDING',
                        'video': cached_video, 'raw': str(raw_path), 'audio_mode': audio_mode,
                        'warnings': []}
            if final_path.is_file():
                _fail('DELIVERY_RECONCILIATION_REQUIRED')

        warnings = []
        if use_wan_audio:
            raw_meta = _probe(str(raw_path), kind='video', mode='offline')
            if not raw_meta.get('audio'):
                return {'completed': False, 'phase': 'STOPPED', 'error_code': 'AUDIO_MISSING',
                        'technical_status': 'CHECKS_FAILED', 'visual_status': 'NOT_REVIEWED',
                        'acceptance': 'PENDING', 'video': None, 'raw': str(raw_path),
                        'audio_mode': audio_mode, 'warnings': ['Wan audio enabled but raw has no decodable audio track']}
            actual_final = str(raw_path)
            final_hash = raw_asset['sha256']
            video_pkts = self._stream_packets(raw_path, 'video')
            audio_pkts = self._stream_packets(raw_path, 'audio')
            if video_pkts is None or audio_pkts is None:
                _fail('ARTIFACT_MISMATCH')
            verification = {'video': video_pkts, 'audio': audio_pkts}
            metadata = {'duration': raw_meta.get('duration'), 'width': raw_meta.get('width'),
                        'height': raw_meta.get('height'), 'fps': raw_meta.get('fps'),
                        'has_audio': True}
        else:
            source_meta_probe = _probe(str(source_path), kind='video', mode='source')
            if not source_meta_probe.get('audio'):
                return {'completed': False, 'phase': 'STOPPED', 'error_code': 'SOURCE_AUDIO_MISSING',
                        'technical_status': 'CHECKS_FAILED', 'visual_status': 'NOT_REVIEWED',
                        'acceptance': 'PENDING', 'video': None, 'raw': str(raw_path),
                        'audio_mode': audio_mode, 'warnings': ['Source video has no decodable audio track']}
            raw_meta = _probe(str(raw_path), kind='video', mode='offline')
            raw_dur = raw_meta.get('duration')
            source_dur = source_meta_probe.get('duration')
            raw_fps = raw_meta.get('fps')
            source_fps = source_meta_probe.get('fps')
            if raw_dur is None or source_dur is None or raw_fps is None or source_fps is None:
                _fail('AUDIO_METADATA_INVALID')
            tolerance = max(1.0 / max(float(source_fps), 1), 1.0 / max(float(raw_fps), 1))
            if abs(float(raw_dur) - float(source_dur)) > tolerance:
                return {'completed': False, 'phase': 'STOPPED', 'error_code': 'AUDIO_DURATION_MISMATCH',
                        'technical_status': 'CHECKS_FAILED', 'visual_status': 'NOT_REVIEWED',
                        'acceptance': 'PENDING', 'video': None, 'raw': str(raw_path),
                        'audio_mode': audio_mode,
                        'warnings': [f'Duration mismatch: raw={raw_dur}s source={source_dur}s tolerance={tolerance}s']}

            ffmpeg = __import__('shutil').which('ffmpeg')
            if not ffmpeg:
                _fail('RUNTIME_UNAVAILABLE')

            import tempfile
            dir_fd = state._absolute_fd(str(delivery_dir), directory=True, create_directory=True)
            os.close(dir_fd)
            if final_path.exists():
                _fail('DELIVERY_RECONCILIATION_REQUIRED')
            with tempfile.TemporaryDirectory(prefix='.mux-', dir=str(delivery_dir)) as tmp_dir:
                os.chmod(tmp_dir, 0o700)
                temp_out = Path(tmp_dir) / 'muxed.mp4'
                try:
                    cmd = [ffmpeg, '-nostdin', '-v', 'error', '-n',
                           '-i', str(raw_path), '-i', str(source_path),
                           '-c:v', 'copy', '-c:a', 'copy',
                           '-map', '0:v:0', '-map', '1:a:0',
                           '-movflags', '+faststart', str(temp_out)]
                    import subprocess as _sp
                    proc = _sp.run(cmd, capture_output=True, timeout=300, shell=False,
                                  env={'PATH': os.environ.get('PATH', '')})
                    if proc.returncode != 0:
                        raise VideoEditError('AUDIO_MUX_FAILED', 'ffmpeg audio mux failed')
                except (_sp.TimeoutExpired, OSError) as exc:
                    raise VideoEditError('AUDIO_MUX_FAILED', f'ffmpeg unavailable or timed out: {exc}')
                except VideoEditError:
                    raise
                except Exception as exc:
                    raise VideoEditError('AUDIO_MUX_FAILED', f'ffmpeg unexpected error: {exc}')

                mux_meta = _probe(str(temp_out), kind='video', mode='offline')
                if not mux_meta.get('audio'):
                    _fail('AUDIO_MUX_FAILED')

                raw_video_pkts = self._stream_packets(raw_path, 'video')
                mux_video_pkts = self._stream_packets(temp_out, 'video')
                source_audio_pkts = self._stream_packets(source_path, 'audio')
                mux_audio_pkts = self._stream_packets(temp_out, 'audio')
                if (raw_video_pkts is None or mux_video_pkts is None
                        or source_audio_pkts is None or mux_audio_pkts is None):
                    _fail('ARTIFACT_MISMATCH')
                if raw_video_pkts['sha256'] != mux_video_pkts['sha256'] or raw_video_pkts['packet_count'] != mux_video_pkts['packet_count']:
                    _fail('ARTIFACT_MISMATCH')
                if source_audio_pkts['sha256'] != mux_audio_pkts['sha256'] or source_audio_pkts['packet_count'] != mux_audio_pkts['packet_count']:
                    _fail('ARTIFACT_MISMATCH')

                dur_diff = abs(float(raw_dur) - float(source_dur))
                if dur_diff > 0:
                    warnings.append(f'Source/raw duration difference: {dur_diff:.4f}s (within tolerance)')

                os.chmod(str(temp_out), 0o600)
                directory_fd = state._absolute_fd(str(delivery_dir), directory=True)
                try:
                    os.link(str(temp_out), 'final.mp4', dst_dir_fd=directory_fd, follow_symlinks=False)
                except FileExistsError:
                    _fail('DELIVERY_RECONCILIATION_REQUIRED')
                finally:
                    os.close(directory_fd)
                os.unlink(str(temp_out))

            actual_final = str(final_path)
            final_hash = state.hash_file(str(final_path))
            verification = {'video': mux_video_pkts, 'audio': mux_audio_pkts}
            metadata = {'duration': raw_dur, 'width': raw_meta.get('width'),
                        'height': raw_meta.get('height'), 'fps': raw_fps,
                        'has_audio': True}

        receipt = {'task_id': store.state['task_id'], 'audio_mode': audio_mode,
                   'raw_sha256': raw_asset['sha256'],
                   'source_sha256': source_asset.get('sha256'),
                   'final_sha256': final_hash,
                   'config_fingerprint': config_fingerprint,
                   'verification': verification,
                   'metadata': metadata}
        store.write('delivery-receipt.json', receipt)
        if not use_wan_audio:
            store.bind(final_path)
        store.set_phase('DELIVERED')
        return {'completed': True, 'phase': 'DELIVERED', 'technical_status': 'CHECKS_PASSED',
                'visual_status': 'NOT_REVIEWED', 'acceptance': 'PENDING',
                'video': actual_final, 'raw': str(raw_path), 'audio_mode': audio_mode,
                'warnings': warnings}
