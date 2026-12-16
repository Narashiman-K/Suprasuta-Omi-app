// CallCapture: records a call as two tracks for Suprasuta Omi Recorder.
//   mic track: the default communications microphone (you)
//   app track: only the sound of one app and its child processes (the other people), or all laptop sound
// Each track is a file of blocks [int64 QPC time in 100 ns][int32 frame count][int16 mono samples], flushed to
// disk every second, so a crash loses at most a second. The app aligns the two tracks by the time stamps.
// Usage: CallCapture --mic <file> --app <file> (--pid <id> | --system) [--rest <file>] [--parent <pid>]
//        --mics <prefix>: every active microphone, one track each (<prefix>0.cap, 1, ...), including ones that
//        appear during the call (a headset); --outs <prefix>: the same for every active sound output, recorded
//        from the output itself (catches a Bluetooth headset's call output that per-app capture misses)
//        --rest: a backup track of all sound except this helper, taken before the volume control (so it works
//        with the speakers muted); used when the call app's own track turns out silent
//        CallCapture --watch [--parent <pid>]   prints, every second, which processes have an active
//        microphone session: {"ev":"mic","pids":[1234,5678],"render":[...]} (how calls are found; "render" lists
//        processes playing sound, for diagnosis)
// Stops when its standard input closes or the line "stop" arrives, or when the parent process ends.
// Prints one JSON line per second: {"ev":"level","mic":0.012,"app":0.034}
// Build: C:\Windows\Microsoft.NET\FrameworkArm64\v4.0.30319\csc.exe /nologo /optimize /out:CallCapture.exe CallCapture.cs
using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

static class P
{
    static volatile bool stop;
    static double micLvl, appLvl;
    static readonly object lk = new object();

    [MTAThread]
    static int Main(string[] a)
    {
        string mic = null, app = null, rest = null, mics = null, outs = null; int pid = 0, parent = 0; bool sys = false, watch = false;
        for (int i = 0; i < a.Length; i++)
        {
            if (a[i] == "--mic") mic = a[++i];
            else if (a[i] == "--app") app = a[++i];
            else if (a[i] == "--pid") pid = int.Parse(a[++i]);
            else if (a[i] == "--parent") parent = int.Parse(a[++i]);
            else if (a[i] == "--system") sys = true;
            else if (a[i] == "--watch") watch = true;
            else if (a[i] == "--rest") rest = a[++i];
            else if (a[i] == "--mics") mics = a[++i];
            else if (a[i] == "--outs") outs = a[++i];
        }
        if (watch) return Watch(parent);
        try
        {
            Track m = mic == null ? null : Track.Mic(mic);
            Track t = app == null ? null : (sys || pid == 0 ? Track.SystemLoopback(app) : Track.ProcessLoopback(app, pid, false));
            Track r = null;
            if (rest != null) { try { r = Track.ProcessLoopback(rest, Process.GetCurrentProcess().Id, true); } catch (Exception e) { Say("{\"ev\":\"warn\",\"msg\":\"backup track: " + e.Message.Replace("\"", "'") + "\"}"); } }
            var micSet = mics == null ? null : new Endpoints(1, mics);
            var outSet = outs == null ? null : new Endpoints(0, outs);
            if (micSet != null) micSet.Scan(); if (outSet != null) outSet.Scan();
            Say("{\"ev\":\"started\",\"app_mode\":\"" + (t == null ? "none" : t.Mode) + "\"}");
            var th = new Thread(() => { try { while (!stop) { var l = Console.ReadLine(); if (l == null || l.Trim() == "stop") break; } } catch { } stop = true; });
            th.IsBackground = true; th.Start();
            var sw = Stopwatch.StartNew(); int scanTick = 0;
            while (!stop)
            {
                bool any = false;
                if (m != null) any |= m.Pump(ref micLvl);
                if (t != null) any |= t.Pump(ref appLvl);
                double restLvl = 0; if (r != null) any |= r.Pump(ref restLvl);
                if (micSet != null) any |= micSet.Pump(ref micLvl);
                if (outSet != null) any |= outSet.Pump(ref appLvl);
                if (restLvl > appLvl) appLvl = restLvl;
                if (!any) Thread.Sleep(10);
                if (sw.ElapsedMilliseconds >= 1000)
                {
                    sw.Restart();
                    if (m != null) m.Flush();
                    if (t != null) t.Flush();
                    if (r != null) r.Flush();
                    if (micSet != null) { micSet.Flush(); if (++scanTick % 3 == 0) micSet.Scan(); }
                    if (outSet != null) { outSet.Flush(); if (scanTick % 3 == 0) outSet.Scan(); }
                    Say(string.Format(System.Globalization.CultureInfo.InvariantCulture, "{{\"ev\":\"level\",\"mic\":{0:0.0000},\"app\":{1:0.0000}}}", micLvl, appLvl));
                    micLvl = appLvl = 0;
                    if (parent != 0) { try { if (Process.GetProcessById(parent).HasExited) stop = true; } catch { stop = true; } }
                }
            }
            if (m != null) m.Close();
            if (t != null) t.Close();
            if (r != null) r.Close();
            if (micSet != null) micSet.Close(); if (outSet != null) outSet.Close();
            Say("{\"ev\":\"stopped\"}");
            return 0;
        }
        catch (Exception e)
        {
            Say("{\"ev\":\"error\",\"msg\":\"" + e.Message.Replace("\\", "/").Replace("\"", "'").Replace("\r", " ").Replace("\n", " ") + "\"}");
            return 1;
        }
    }

    static int Watch(int parent)
    {
        var th = new Thread(() => { try { while (Console.ReadLine() != null) { } } catch { } stop = true; });
        th.IsBackground = true; th.Start();
        int me = Process.GetCurrentProcess().Id;
        while (!stop)
        {
            var pids = new System.Collections.Generic.List<int>();
            var rend = new System.Collections.Generic.List<int>();
            try
            {
              foreach (int flow in new[] { 1, 0 })
              {
                var list = flow == 1 ? pids : rend;
                var en = (IMMDeviceEnumerator)new MMDeviceEnumerator();
                IntPtr colp; Marshal.ThrowExceptionForHR(en.EnumAudioEndpoints(flow, 1, out colp)); // capture or render, active
                var col = (IMMDeviceCollection)Marshal.GetObjectForIUnknown(colp); Marshal.Release(colp);
                uint n; col.GetCount(out n);
                for (uint i = 0; i < n; i++)
                {
                    IMMDevice d; col.Item(i, out d);
                    object o; Guid g = typeof(IAudioSessionManager2).GUID;
                    if (d.Activate(ref g, 23, IntPtr.Zero, out o) != 0) continue;
                    var mgr = (IAudioSessionManager2)o;
                    IAudioSessionEnumerator se; if (mgr.GetSessionEnumerator(out se) != 0) continue;
                    int cnt; se.GetCount(out cnt);
                    for (int k = 0; k < cnt; k++)
                    {
                        IAudioSessionControl2 sc; se.GetSession(k, out sc);
                        int state; sc.GetState(out state);
                        uint p; sc.GetProcessId(out p);
                        if (state == 1 && p != 0 && p != me && !list.Contains((int)p)) list.Add((int)p);
                        Marshal.ReleaseComObject(sc);
                    }
                    Marshal.ReleaseComObject(se); Marshal.ReleaseComObject(mgr); Marshal.ReleaseComObject(d);
                }
                Marshal.ReleaseComObject(col); Marshal.ReleaseComObject(en);
              }
                Say("{\"ev\":\"mic\",\"pids\":[" + string.Join(",", pids) + "],\"render\":[" + string.Join(",", rend) + "]}");
            }
            catch (Exception e) { Say("{\"ev\":\"error\",\"msg\":\"" + e.Message.Replace("\"", "'") + "\"}"); }
            if (parent != 0) { try { if (Process.GetProcessById(parent).HasExited) break; } catch { break; } }
            for (int i = 0; i < 10 && !stop; i++) Thread.Sleep(100);
        }
        return 0;
    }

    public static void Note(string s) { Say(s); }
    static void Say(string s) { lock (lk) { Console.Out.WriteLine(s); Console.Out.Flush(); } }
}

class Track
{
    public string Mode;
    IAudioClient client; IAudioCaptureClient cap; FileStream fs; BinaryWriter w;
    int ch, bits; bool isFloat; long framesWritten; long t0Qpc = -1; int rate;

    static Track Open(string path, IAudioClient c, IntPtr fmt, uint flags, string mode)
    {
        var t = new Track { client = c, Mode = mode };
        t.ReadFormat(fmt);
        int hr = c.Initialize(0, flags, 2000000, 0, fmt, IntPtr.Zero);
        if (hr != 0) throw new Exception(mode + " Initialize failed 0x" + hr.ToString("X8"));
        object o; Guid g = typeof(IAudioCaptureClient).GUID;
        hr = c.GetService(ref g, out o); if (hr != 0) throw new Exception("GetService 0x" + hr.ToString("X8"));
        t.cap = (IAudioCaptureClient)o;
        t.fs = new FileStream(path, FileMode.Create, FileAccess.Write, FileShare.Read);
        t.w = new BinaryWriter(t.fs);
        t.w.Write(System.Text.Encoding.ASCII.GetBytes("OMICAP1\n"));
        t.w.Write(t.rate);
        hr = c.Start(); if (hr != 0) throw new Exception("Start 0x" + hr.ToString("X8"));
        return t;
    }

    void ReadFormat(IntPtr f)
    {
        int tag = Marshal.ReadInt16(f, 0);
        ch = Marshal.ReadInt16(f, 2); rate = Marshal.ReadInt32(f, 4); bits = Marshal.ReadInt16(f, 14);
        isFloat = tag == 3;
        if (tag == unchecked((short)0xFFFE)) isFloat = Marshal.ReadInt16(f, 24) == 3; // SubFormat starts at offset 24
    }

    public bool Dead;

    public static Track FromDevice(string path, IMMDevice d, bool loopback)
    {
        object o; Guid g = typeof(IAudioClient).GUID;
        Marshal.ThrowExceptionForHR(d.Activate(ref g, 23, IntPtr.Zero, out o));
        var c = (IAudioClient)o; IntPtr fmt; Marshal.ThrowExceptionForHR(c.GetMixFormat(out fmt));
        return Open(path, c, fmt, loopback ? 0x00020000u : 0u, loopback ? "output" : "mic");
    }

    public static Track Mic(string path)
    {
        var en = (IMMDeviceEnumerator)new MMDeviceEnumerator();
        IMMDevice d; Marshal.ThrowExceptionForHR(en.GetDefaultAudioEndpoint(1, 2, out d)); // eCapture, eCommunications
        object o; Guid g = typeof(IAudioClient).GUID;
        Marshal.ThrowExceptionForHR(d.Activate(ref g, 23, IntPtr.Zero, out o));
        var c = (IAudioClient)o; IntPtr fmt; Marshal.ThrowExceptionForHR(c.GetMixFormat(out fmt));
        return Open(path, c, fmt, 0, "mic");
    }

    public static Track SystemLoopback(string path)
    {
        var en = (IMMDeviceEnumerator)new MMDeviceEnumerator();
        IMMDevice d; Marshal.ThrowExceptionForHR(en.GetDefaultAudioEndpoint(0, 2, out d)); // eRender, eCommunications
        object o; Guid g = typeof(IAudioClient).GUID;
        Marshal.ThrowExceptionForHR(d.Activate(ref g, 23, IntPtr.Zero, out o));
        var c = (IAudioClient)o; IntPtr fmt; Marshal.ThrowExceptionForHR(c.GetMixFormat(out fmt));
        return Open(path, c, fmt, 0x00020000, "system"); // AUDCLNT_STREAMFLAGS_LOOPBACK
    }

    public static Track ProcessLoopback(string path, int pid, bool exclude)
    {
        IntPtr prm = Marshal.AllocHGlobal(12);
        Marshal.WriteInt32(prm, 0, 1);       // AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        Marshal.WriteInt32(prm, 4, pid);     // TargetProcessId
        Marshal.WriteInt32(prm, 8, exclude ? 1 : 0); // 0: include the target's process tree, 1: everything except it
        IntPtr pv = Marshal.AllocHGlobal(24);
        for (int i = 0; i < 24; i++) Marshal.WriteByte(pv, i, 0);
        Marshal.WriteInt16(pv, 0, 65);       // VT_BLOB
        Marshal.WriteInt32(pv, 8, 12);       // cbSize
        Marshal.WriteIntPtr(pv, 16, prm);    // pBlobData
        var h = new Handler();
        IActivateAudioInterfaceAsyncOperation op;
        Guid g = typeof(IAudioClient).GUID;
        int hr = Native.ActivateAudioInterfaceAsync("VAD\\Process_Loopback", ref g, pv, h, out op);
        if (hr != 0) throw new Exception("ActivateAudioInterfaceAsync 0x" + hr.ToString("X8"));
        if (!h.Done.WaitOne(5000)) throw new Exception("process audio did not open");
        int ahr; object o; op.GetActivateResult(out ahr, out o);
        if (ahr != 0) throw new Exception("process audio refused 0x" + ahr.ToString("X8"));
        IntPtr fmt = Marshal.AllocHGlobal(18);
        Marshal.WriteInt16(fmt, 0, 1); Marshal.WriteInt16(fmt, 2, 2); Marshal.WriteInt32(fmt, 4, 48000);
        Marshal.WriteInt32(fmt, 8, 48000 * 4); Marshal.WriteInt16(fmt, 12, 4); Marshal.WriteInt16(fmt, 14, 16); Marshal.WriteInt16(fmt, 16, 0);
        // LOOPBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY
        return Open(path, (IAudioClient)o, fmt, 0x00020000 | 0x80000000 | 0x08000000, exclude ? "all-but-self" : "process");
    }

    public bool Pump(ref double lvl)
    {
        bool any = false;
        uint n;
        while (true)
        {
            int nhr = cap.GetNextPacketSize(out n);
            if (nhr != 0) { Dead = true; break; }   // the device went away (e.g. headphones disconnected)
            if (n == 0) break;
            IntPtr data; uint frames, flags; ulong dev, qpc;
            if (cap.GetBuffer(out data, out frames, out flags, out dev, out qpc) != 0) break;
            var mono = new short[frames];
            double sum = 0;
            if ((flags & 2) == 0) // not AUDCLNT_BUFFERFLAGS_SILENT
            {
                int step = ch * bits / 8;
                for (int i = 0; i < frames; i++)
                {
                    double acc = 0;
                    for (int c = 0; c < ch; c++)
                    {
                        int off = i * step + c * bits / 8;
                        if (isFloat && bits == 32) acc += BitConverter.ToSingle(BitConverter.GetBytes(Marshal.ReadInt32(data, off)), 0);
                        else if (bits == 16) acc += Marshal.ReadInt16(data, off) / 32768.0;
                        else if (bits == 32) acc += Marshal.ReadInt32(data, off) / 2147483648.0;
                        else if (bits == 24) acc += ((Marshal.ReadByte(data, off) << 8 | Marshal.ReadByte(data, off + 1) << 16 | Marshal.ReadByte(data, off + 2) << 24) >> 8) / 8388608.0;
                    }
                    acc /= ch;
                    sum += acc * acc;
                    if (acc > 1) acc = 1; else if (acc < -1) acc = -1;
                    mono[i] = (short)(acc * 32767);
                }
            }
            cap.ReleaseBuffer(frames);
            // time stamp: the device's QPC time, or (if missing) the running count of frames
            long t = (flags & 4) == 0 && qpc != 0 ? (long)qpc : -1; // 4 = TIMESTAMP_ERROR
            if (t < 0) t = (t0Qpc < 0 ? 0 : t0Qpc) + framesWritten * 10000000L / rate;
            if (t0Qpc < 0) t0Qpc = t;
            w.Write(t); w.Write((int)frames);
            var b = new byte[frames * 2]; Buffer.BlockCopy(mono, 0, b, 0, b.Length); w.Write(b);
            framesWritten += frames;
            if (frames > 0) lvl = Math.Max(lvl, Math.Sqrt(sum / frames));
            any = true;
        }
        return any;
    }

    public void Flush() { try { w.Flush(); fs.Flush(true); } catch { } }
    public void Close() { try { client.Stop(); } catch { } Flush(); try { w.Close(); } catch { } }
}

// Every active endpoint of one kind (1 = microphones, 0 = outputs), one track each. Scan() adds endpoints that
// appear later (a headset switching to its call profile) and reopens one that came back after going away.
class Endpoints
{
    readonly int flow; readonly string prefix; int next;
    readonly System.Collections.Generic.Dictionary<string, Track> open = new System.Collections.Generic.Dictionary<string, Track>();
    public Endpoints(int flow, string prefix) { this.flow = flow; this.prefix = prefix; }
    public void Scan()
    {
        try
        {
            var en = (IMMDeviceEnumerator)new MMDeviceEnumerator();
            IntPtr colp; if (en.EnumAudioEndpoints(flow, 1, out colp) != 0) return;
            var col = (IMMDeviceCollection)Marshal.GetObjectForIUnknown(colp); Marshal.Release(colp);
            uint n; col.GetCount(out n);
            for (uint i = 0; i < n; i++)
            {
                IMMDevice d; if (col.Item(i, out d) != 0) continue;
                string id; if (d.GetId(out id) != 0 || id == null) continue;
                Track t;
                if (open.TryGetValue(id, out t) && !t.Dead) continue;
                if (t != null) { t.Close(); open.Remove(id); }
                try
                {
                    int k = next++;
                    open[id] = Track.FromDevice(prefix + k + ".cap", d, flow == 0);
                    P.Note("{\"ev\":\"" + (flow == 0 ? "out" : "mic") + "\",\"k\":" + k + ",\"id\":\"" + id.Replace("\\", "/").Replace("\"", "'") + "\"}");
                }
                catch (Exception e) { P.Note("{\"ev\":\"warn\",\"msg\":\"endpoint " + e.Message.Replace("\"", "'") + "\"}"); }
            }
        }
        catch { }
    }
    public bool Pump(ref double lvl)
    {
        bool any = false;
        foreach (var t in open.Values) if (!t.Dead) { double l = 0; try { any |= t.Pump(ref l); } catch { t.Dead = true; } if (l > lvl) lvl = l; }
        return any;
    }
    public void Flush() { foreach (var t in open.Values) t.Flush(); }
    public void Close() { foreach (var t in open.Values) { try { t.Close(); } catch { } } }
}

[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumerator { }

[ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceEnumerator
{
    [PreserveSig] int EnumAudioEndpoints(int dataFlow, int stateMask, out IntPtr devices);
    [PreserveSig] int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice device);
}

[ComImport, Guid("0BD7A1BE-7A1A-44DB-8397-CC5392387B5E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceCollection
{
    [PreserveSig] int GetCount(out uint n);
    [PreserveSig] int Item(uint i, out IMMDevice d);
}

[ComImport, Guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionManager2
{
    [PreserveSig] int GetAudioSessionControl(IntPtr guid, int flags, out IntPtr ctl);
    [PreserveSig] int GetSimpleAudioVolume(IntPtr guid, int flags, out IntPtr vol);
    [PreserveSig] int GetSessionEnumerator(out IAudioSessionEnumerator e);
}

[ComImport, Guid("E2F5BB11-0570-40CA-ACDD-3AA01277DEE8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionEnumerator
{
    [PreserveSig] int GetCount(out int n);
    [PreserveSig] int GetSession(int i, out IAudioSessionControl2 s);
}

[ComImport, Guid("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionControl2
{
    [PreserveSig] int GetState(out int state);
    [PreserveSig] int GetDisplayName(out IntPtr s);
    [PreserveSig] int SetDisplayName(IntPtr s, IntPtr ctx);
    [PreserveSig] int GetIconPath(out IntPtr s);
    [PreserveSig] int SetIconPath(IntPtr s, IntPtr ctx);
    [PreserveSig] int GetGroupingParam(out Guid g);
    [PreserveSig] int SetGroupingParam(ref Guid g, IntPtr ctx);
    [PreserveSig] int RegisterAudioSessionNotification(IntPtr n);
    [PreserveSig] int UnregisterAudioSessionNotification(IntPtr n);
    [PreserveSig] int GetSessionIdentifier(out IntPtr s);
    [PreserveSig] int GetSessionInstanceIdentifier(out IntPtr s);
    [PreserveSig] int GetProcessId(out uint pid);
}

[ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice
{
    [PreserveSig] int Activate(ref Guid iid, int clsCtx, IntPtr activationParams, [MarshalAs(UnmanagedType.IUnknown)] out object iface);
    [PreserveSig] int OpenPropertyStore(int access, out IntPtr store);
    [PreserveSig] int GetId([MarshalAs(UnmanagedType.LPWStr)] out string id);
}

[ComImport, Guid("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioClient
{
    [PreserveSig] int Initialize(int shareMode, uint streamFlags, long bufferDuration, long periodicity, IntPtr format, IntPtr sessionGuid);
    [PreserveSig] int GetBufferSize(out uint frames);
    [PreserveSig] int GetStreamLatency(out long latency);
    [PreserveSig] int GetCurrentPadding(out uint padding);
    [PreserveSig] int IsFormatSupported(int shareMode, IntPtr format, out IntPtr closest);
    [PreserveSig] int GetMixFormat(out IntPtr format);
    [PreserveSig] int GetDevicePeriod(out long def, out long min);
    [PreserveSig] int Start();
    [PreserveSig] int Stop();
    [PreserveSig] int Reset();
    [PreserveSig] int SetEventHandle(IntPtr h);
    [PreserveSig] int GetService(ref Guid iid, [MarshalAs(UnmanagedType.IUnknown)] out object service);
}

[ComImport, Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioCaptureClient
{
    [PreserveSig] int GetBuffer(out IntPtr data, out uint frames, out uint flags, out ulong devicePosition, out ulong qpcPosition);
    [PreserveSig] int ReleaseBuffer(uint frames);
    [PreserveSig] int GetNextPacketSize(out uint frames);
}

[ComImport, Guid("72A22D78-CDE4-431D-B8CC-843A71199B6D"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IActivateAudioInterfaceAsyncOperation
{
    void GetActivateResult(out int hr, [MarshalAs(UnmanagedType.IUnknown)] out object iface);
}

[ComImport, Guid("41D949AB-9862-444A-80F6-C261334DA5EB"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IActivateAudioInterfaceCompletionHandler
{
    void ActivateCompleted(IActivateAudioInterfaceAsyncOperation op);
}

[ComImport, Guid("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAgileObject { }

[ClassInterface(ClassInterfaceType.None)]
class Handler : IActivateAudioInterfaceCompletionHandler, IAgileObject
{
    public readonly ManualResetEvent Done = new ManualResetEvent(false);
    public void ActivateCompleted(IActivateAudioInterfaceAsyncOperation op) { Done.Set(); }
}

static class Native
{
    [DllImport("Mmdevapi.dll", ExactSpelling = true, PreserveSig = true)]
    public static extern int ActivateAudioInterfaceAsync([MarshalAs(UnmanagedType.LPWStr)] string path, ref Guid iid,
        IntPtr activationParams, IActivateAudioInterfaceCompletionHandler handler, out IActivateAudioInterfaceAsyncOperation op);
}
