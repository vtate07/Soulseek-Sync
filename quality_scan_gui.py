"""Read-only quality scans and recovery for earlier staged downloads."""
from pathlib import Path
import queue
import threading


def show(app):
    tk, ttk, engine, runtime = app.tk, app.ttk, app.engine, app.runtime
    window = tk.Toplevel(app.root)
    window.title('Audio Quality')
    window.geometry('1050x590')
    frame = ttk.Frame(window, padding=12)
    frame.pack(fill='both', expand=True)
    cfg = engine.config_load()
    playlists = {'Playlist: ' + p['name']: p for p in cfg.get('playlists', [])}
    source = tk.StringVar(value='Custom folder')
    preset = tk.StringVar(value=engine.audio_quality.preset_name(cfg.get('quality_preset')))
    status = tk.StringVar(value='Choose a downloaded playlist or folder.')
    detail = tk.StringVar(value='')
    tasks = queue.Queue()
    rows, pending = [], {}
    stop = threading.Event()
    busy = False

    toolbar = ttk.Frame(frame)
    toolbar.pack(fill='x', pady=(0, 8))
    ttk.Combobox(toolbar, textvariable=source, state='readonly', width=40,
                 values=('Custom folder', *playlists, 'Earlier staged downloads')).pack(side='left')
    start = ttk.Button(toolbar, text='Open', command=lambda: refresh())
    start.pack(side='left', padx=6)
    cancel = ttk.Button(toolbar, text='Stop', command=stop.set, state='disabled')
    cancel.pack(side='left')
    ttk.Label(toolbar, text='Quality preset').pack(side='left', padx=(12, 5))
    preset_box = ttk.Combobox(toolbar, textvariable=preset, state='readonly', width=10,
                              values=tuple(engine.audio_quality.PRESETS))
    preset_box.pack(side='left')

    def save_preset(_event=None):
        try:
            current = engine.config_load()
            current['quality_preset'] = preset.get()
            engine.config_save(current)
            status.set(f'{preset.get()} saved. Open the selection again to apply it to the displayed results.')
        except (OSError, ValueError) as exc:
            status.set(str(exc))

    preset_box.bind('<<ComboboxSelected>>', save_preset)
    ttk.Label(frame, textvariable=status, wraplength=970).pack(anchor='w')
    table = ttk.Frame(frame)
    table.pack(fill='both', expand=True, pady=8)
    tree = ttk.Treeview(table, columns=('status', 'file', 'reason'), show='headings', selectmode='browse')
    for key, width in (('status', 85), ('file', 320), ('reason', 620)):
        tree.heading(key, text=key.capitalize())
        tree.column(key, width=width, stretch=key == 'reason')
    scroll = ttk.Scrollbar(table, command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tree.pack(side='left', fill='both', expand=True)
    scroll.pack(side='right', fill='y')
    ttk.Label(frame, textvariable=detail, wraplength=970).pack(fill='x', pady=(0, 8))
    actions = ttk.Frame(frame)
    actions.pack(fill='x')

    def selected():
        selection = tree.selection()
        return int(selection[0]) if selection else None

    def buttons():
        index = selected()
        start.configure(state='disabled' if busy else 'normal')
        preset_box.configure(state='disabled' if busy else 'readonly')
        cancel.configure(state='normal' if busy else 'disabled')
        save.configure(state='normal' if rows and not busy else 'disabled')
        for button in (picture, listen):
            button.configure(state='normal' if index is not None and not busy else 'disabled')
        entry = pending.get(index)
        approve.configure(state='normal' if entry and entry['ready'] and not busy else 'disabled')
        dismiss.configure(state='normal' if entry and not busy else 'disabled')

    def inspect(_event=None):
        index = selected()
        if index is None:
            detail.set('')
        else:
            file, analysis = rows[index]
            meta = analysis.get('metadata', {})
            duration = analysis.get('decoded_duration')
            measurements = []
            if meta:
                measurements.append(f"{meta.get('codec', '')} · {meta.get('sample_rate', '')} Hz · "
                                    f"{meta.get('channels', '')} channels · {meta.get('kbps', '')} kbps")
            if duration is not None:
                measurements.append(f'{duration:.2f}s decoded')
            peaks = analysis.get('channel_peaks', ())
            if peaks:
                measurements.append(' · '.join(
                    f"Ch {n} peak {channel['peak']:.3f}, {channel['near_full_scale_percent']:.3f}% near rail, "
                    f"{channel['longest_flat_top']} flat-top samples"
                    for n, channel in enumerate(peaks, 1)))
            measurements.extend(analysis.get('information', ()))
            if index in pending:
                measurements.append(f"Intended destination {pending[index]['destination']}")
            detail.set('\n'.join((str(file), analysis['reason'], ' · '.join(measurements))).strip())
        buttons()

    def launch(work):
        nonlocal busy
        busy = True
        stop.clear()
        buttons()

        def run():
            try:
                with runtime.use_tools(cfg.get('tools', {})), runtime.use_cancellation(stop.is_set):
                    work()
            except KeyboardInterrupt:
                tasks.put(('status', 'Stopped. Completed measurements can be reused on the next scan.'))
            except Exception as exc:
                tasks.put(('status', str(exc)))
            finally:
                tasks.put(('finished', None))
        threading.Thread(target=run, daemon=True).start()

    def refresh():
        target = source.get()
        folder = None
        if target == 'Custom folder':
            folder = app.filedialog.askdirectory(parent=window, initialdir=app.library_root, mustexist=True)
            if not folder:
                return
        rows.clear()
        pending.clear()
        tree.delete(*tree.get_children())
        detail.set('')
        status.set('Finding files…')

        def run():
            if target == 'Earlier staged downloads':
                entries = engine.quality_reviews()
                for entry in entries:
                    file = Path(entry['source'] or entry['path'])
                    analysis = engine.analyze_audio(file)
                    tasks.put(('row', (file, {**analysis, 'status': 'REVIEW', 'reason': entry['reason']}, entry)))
                tasks.put(('status', f'{len(entries)} pending downloads'))
                return
            paths = engine.quality_targets(folder) if folder else engine.playlist_quality_paths(playlists[target])
            for i, (file, analysis) in enumerate(engine.scan_quality(paths, canceled=stop.is_set), 1):
                tasks.put(('row', (file, analysis, None)))
                tasks.put(('status', f'Scanned {i} of {len(paths)} files'))
            tasks.put(('status', 'Scan stopped. Completed results are cached.' if stop.is_set()
                       else f'Scan complete · {len(paths)} files'))
        launch(run)

    def save_report():
        path = app.filedialog.asksaveasfilename(parent=window, defaultextension='.csv',
                                               initialfile='audio-quality.csv', filetypes=[('CSV', '*.csv')])
        if path:
            launch(lambda: (engine.write_quality_csv(rows, path), tasks.put(('status', f'Saved {path}'))))

    def open_spectrum():
        file, analysis = rows[selected()]
        status.set(f'Rendering spectrogram for {file.name}…')

        def render():
            picture_path = engine.spectrogram(file, file.stem, duration=analysis.get('decoded_duration') or None)
            if not picture_path:
                raise ValueError('Unable to render a spectrogram for this file')
            runtime.open_folder(picture_path)
            tasks.put(('status', f'Spectrogram saved to {picture_path}'))
        launch(render)

    def resolve(accept):
        entry = pending[selected()]
        if accept and not app.messagebox.askyesno('Approve download',
                'Publish this audio as a new library file? The quality warning stays in the report.', parent=window):
            return

        def apply():
            if accept:
                file = engine.approve_quality_review(entry['destination'])
                tasks.put(('status', f'Published {file}'))
            else:
                engine.dismiss_quality_review(entry['destination'])
                tasks.put(('status', f'Candidate kept at {entry["path"]}'))
            tasks.put(('resolved', entry['destination']))
        launch(apply)

    def poll():
        nonlocal busy
        for _ in range(100):
            try:
                kind, data = tasks.get_nowait()
            except queue.Empty:
                break
            if kind == 'status':
                status.set(data)
            elif kind == 'finished':
                busy = False
                buttons()
            elif kind == 'resolved':
                index = next(i for i, entry in pending.items() if entry['destination'] == data)
                del pending[index]
                tree.delete(str(index))
                detail.set('')
            else:
                file, analysis, entry = data
                index = len(rows)
                rows.append((file, analysis))
                if entry:
                    pending[index] = entry
                tree.insert('', 'end', iid=str(index), values=('LAST RESORT' if analysis.get('last_resort') else analysis['status'],
                                                                       file.name, analysis['reason']))
        window.after(100, poll)

    save = ttk.Button(actions, text='Export CSV', command=save_report)
    picture = ttk.Button(actions, text='Open spectrogram', command=open_spectrum)

    def open_audio():
        path = rows[selected()][0]
        launch(lambda: runtime.open_folder(path))

    listen = ttk.Button(actions, text='Open audio', command=open_audio)
    approve = ttk.Button(actions, text='Approve download', command=lambda: resolve(True))
    dismiss = ttk.Button(actions, text='Dismiss and keep file', command=lambda: resolve(False))
    for button in (save, picture, listen, approve, dismiss):
        button.pack(side='left', padx=(0, 8))
    tree.bind('<<TreeviewSelect>>', inspect)
    window.bind('<Destroy>', lambda event: stop.set() if event.widget is window else None)
    buttons()
    window.after(100, poll)
