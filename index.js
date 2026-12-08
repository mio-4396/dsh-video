// @ts-nocheck
/**
 * dsh-video —— 让 agent 能"看"视频。
 *
 * 本地链路（不联网、不烧 API）：
 *   ffmpeg   抽帧 + 提音轨
 *   Whisper  音轨转文字（faster-whisper，CUDA 加速）
 *   RapidOCR 画面上的文字（DirectML/CPU）
 *   -> 一份带时间轴的报告（语音 + 画面文字 + 关键帧文件）
 *
 * 工具：
 *   video_probe  元信息
 *   video_watch  完整观看（语音 + 画面文字 + 关键帧）
 *   video_frame  指定时刻抽帧，交给视觉模型/用户看
 */
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, readdirSync, statSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineTool } from '@deepseek-ai/dsh-tools'

const HERE = dirname(fileURLToPath(import.meta.url))
const ENGINE = join(HERE, 'scripts', 'video_engine.py')
const VERSION = '0.1.0'

// ---------------------------------------------------------------- runtime 探测
let cachedPython = null

function isUrl(s) {
  return typeof s === 'string' && /^(https?:\/\/|www\.)/i.test(s)
}

function findPython() {
  if (cachedPython) return cachedPython
  const cands = [
    process.env.DSHVID_PYTHON,
    join(process.env.LOCALAPPDATA || '', 'Programs', 'Python', 'Python312', 'python.exe'),
    join(process.env.LOCALAPPDATA || '', 'Programs', 'Python', 'Python311', 'python.exe'),
    'C:\\Users\\vipanda\\AppData\\Local\\Programs\\Python\\Python312\\python.exe',
    'python3',
    'python',
  ].filter(Boolean)
  for (const c of cands) {
    if (c === 'python' || c === 'python3') continue
    if (existsSync(c)) { cachedPython = c; return c }
  }
  cachedPython = 'python'
  return cachedPython
}

function cacheRoot() {
  // 缓存跟插件同盘：不用系统盘（%USERPROFILE% 通常在 C:）
  const d = process.env.DSHVID_CACHE || join(HERE, 'cache')
  mkdirSync(d, { recursive: true })
  return d
}

function sha1(s) {
  return createHash('sha1').update(s).digest('hex').slice(0, 16)
}

function videoKey(path) {
  if (isUrl(path)) return sha1(path)
  const st = statSync(path)
  return sha1(path + ':' + st.size + ':' + Math.round(st.mtimeMs))
}

function jobDir(path, params) {
  const base = join(cacheRoot(), videoKey(path))
  mkdirSync(base, { recursive: true })
  const sub = join(base, sha1(JSON.stringify(params)))
  mkdirSync(sub, { recursive: true })
  return sub
}

// ---------------------------------------------------------------- 引擎调用
function runEngine(argv, { timeoutMs = 30 * 60_000, signal } = {}) {
  return new Promise((resolve, reject) => {
    const py = findPython()
    const child = spawn(py, [ENGINE, ...argv], {
      windowsHide: true,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
    })
    let out = ''
    let err = ''
    let settled = false
    const done = (fn, v) => { if (!settled) { settled = true; clearTimeout(timer); fn(v) } }
    const timer = setTimeout(() => {
      try { child.kill() } catch { /* ignore */ }
      done(reject, new Error(`引擎超时（${Math.round(timeoutMs / 1000)}s）：${err.slice(-600)}`))
    }, timeoutMs)
    const onAbort = () => { try { child.kill() } catch { /* ignore */ } done(reject, new Error('已取消')) }
    if (signal) signal.addEventListener('abort', onAbort, { once: true })

    child.stdout.on('data', (d) => { out += String(d) })
    child.stderr.on('data', (d) => { err += String(d); if (err.length > 60000) err = err.slice(-40000) })
    child.on('error', (e) => done(reject, new Error(`无法启动 Python（${py}）：${e.message}`)))
    child.on('close', (code) => {
      if (signal) signal.removeEventListener('abort', onAbort)
      const line = out.split(/\r?\n/).find((l) => l.startsWith('RESULT '))
      if (!line) {
        return done(reject, new Error(`引擎失败（exit ${code}）：\n${(err || out).slice(-1500)}`))
      }
      try {
        done(resolve, { result: JSON.parse(line.slice(7)), log: err })
      } catch (e) {
        done(reject, new Error('引擎输出无法解析：' + line.slice(0, 400)))
      }
    })
  })
}

// ---------------------------------------------------------------- 共用
function assertVideo(path) {
  if (!path || typeof path !== 'string') throw new Error('需要提供视频文件绝对路径，或一个网络视频链接（B站/YouTube/…）')
  if (isUrl(path)) return
  if (!existsSync(path)) throw new Error('找不到文件：' + path)
  const st = statSync(path)
  if (!st.isFile()) throw new Error('不是文件：' + path)
}

const COMMON_SHAPE = {
  type: 'object',
  additionalProperties: false,
  properties: {
    ok: { type: 'boolean' },
    summary: { type: 'string' },
    reportPath: { type: 'string' },
    dataPath: { type: 'string' },
    keyframes: {
      type: 'array',
      items: {
        type: 'object',
        additionalProperties: false,
        properties: { t: { type: 'number' }, path: { type: 'string' } },
      },
    },
    elapsedMs: { type: 'number' },
  },
}

// ---------------------------------------------------------------- 工具定义
const probeTool = defineTool({
  name: 'video_probe',
  description:
    `[v${VERSION}] 读取视频的元信息：标题、时长、分辨率、编码、是否有音轨、是否带字幕。` +
    '支持本地文件路径和网络链接（B站、YouTube 等 yt-dlp 支持的站点）。' +
    '网络链接只解析不下载，秒级返回——先用它判断值不值得看。',
  parameters: {
    path: { type: 'string', required: true, description: '视频文件的绝对路径，或网络视频链接（如 https://www.bilibili.com/video/BVxxxx?p=3）' },
  },
  output: {
    schema: COMMON_SHAPE,
    render: (_a, v) => [{ type: 'text', text: v.summary }],
  },
  async execute(args, exec) {
    assertVideo(args.path)
    const t0 = Date.now()
    const { result } = await runEngine(['probe', args.path], { timeoutMs: 60000, signal: exec?.signal })
    const v = result.video || {}
    const a = result.audio
    const audioDesc = !a
      ? '无（无法转写语音）'
      : [a.codec, a.sample_rate ? `${a.sample_rate}Hz` : null, a.channels ? `${a.channels}ch` : null]
          .filter(Boolean).join(' ')
    const capDesc = result.has_embedded_subtitle
      ? `有：${(result.subtitle_streams || []).map((s) => `${s.codec}/${s.language || '?'}`).join(', ')}`
      : (result.has_auto_caption ? '无人工字幕，站点有自动字幕（会尝试抓取）' : '无（若画面烧了字幕，靠 OCR 读）')
    const summary = [
      `${result.title ? '标题：' + result.title : '文件：' + result.path}`,
      ...(result.uploader ? [`作者：${result.uploader}`] : []),
      `时长：${result.duration_hms}（${result.duration} 秒）` +
        (result.size_mb ? `｜约 ${result.size_mb} MB` : '') +
        (result.bitrate_kbps ? `｜${result.bitrate_kbps} kbps` : ''),
      `画面：${v.codec || '无'} ${v.width || '?'}x${v.height || '?'}${v.fps ? ' @ ' + v.fps + ' fps' : ''}`,
      `音轨：${audioDesc}`,
      `字幕：${capDesc}`,
    ].join('\n')
    return { ok: true, summary, elapsedMs: Date.now() - t0 }
  },
})

const watchTool = defineTool({
  name: 'video_watch',
  description:
    `[v${VERSION}] 看视频并产出可读的时间轴报告。支持本地文件和网络链接（B站 / YouTube 等）。` +
    '本地运行，不调用云 API：网络视频由 yt-dlp 下到本机缓存后分析；下载的视频保留复用，' +
    '缓存总量超过 2 GB 时自动淘汰最久未用的。' +
    '四路信息合流：①内嵌字幕轨直接抽原文；②没有字幕时用 Whisper 转写语音；' +
    '③画面上的文字用 OCR 逐帧读取（PPT、代码、软件界面、烧死的字幕都能读）；④按时间抽关键帧图片存盘。' +
    '结果是一份 markdown 报告，直接读就能理解视频在讲什么、画面上是什么。' +
    '耗时：语音约 1/4~1/8 实时（GPU），OCR 约每变化帧 0.5 秒；10 分钟视频首次约 2-3 分钟，' +
    '同一片段重复调用会命中缓存秒回。长视频建议先用 start/duration 只看关键片段。',
  parameters: {
    path: { type: 'string', required: true, description: '视频文件绝对路径，或网络视频链接（如 https://www.bilibili.com/video/BVxxxx?p=3）' },
    start: { type: 'number', description: '从第几秒开始看（默认 0）' },
    duration: { type: 'number', description: '看多长时间（秒）。省略 = 一直到视频结尾' },
    every: { type: 'number', description: '抽帧间隔秒数（默认 2；PPT 类可 3-5，快速操作演示用 1）' },
    hint: { type: 'string', description: '专业术语提示（逗号分隔），可明显改善 Whisper 对专有名词的识别，如 "TESSNG,微观交通仿真,跟驰模型"' },
    skipAsr: { type: 'boolean', description: '跳过语音转写（只要画面文字时用，快很多）' },
    skipOcr: { type: 'boolean', description: '跳过画面文字 OCR（只要语音时用）' },
    maxChars: { type: 'number', description: '返回给模型的报告最大字符数，默认 45000；超出截断并保留完整文件路径' },
  },
  output: {
    schema: COMMON_SHAPE,
    render: (_a, v) => [{ type: 'text', text: v.summary }],
  },
  async execute(args, exec) {
    assertVideo(args.path)
    const t0 = Date.now()
    const params = {
      start: args.start ?? 0,
      duration: args.duration ?? null,
      every: args.every ?? 2,
      hint: args.hint ?? '',
      skipAsr: !!args.skipAsr,
      skipOcr: !!args.skipOcr,
    }
    if (params.skipAsr && params.skipOcr) throw new Error('skipAsr 和 skipOcr 不能同时为真，否则没有任何可看的输入')

    const outdir = jobDir(args.path, params)
    const reportPath = join(outdir, 'report.md')
    let result
    if (existsSync(reportPath) && existsSync(join(outdir, 'data.json'))) {
      result = { report: reportPath, data: join(outdir, 'data.json'), cached: true }
    } else {
      const argv = ['watch', args.path, '--out', outdir, '--every', String(params.every)]
      if (params.start) argv.push('--start', String(params.start))
      if (params.duration) argv.push('--dur', String(params.duration))
      if (params.hint) argv.push('--prompt', String(params.hint))
      if (params.skipAsr) argv.push('--no-asr')
      if (params.skipOcr) argv.push('--no-ocr')
      const run = await runEngine(argv, { timeoutMs: 45 * 60_000, signal: exec?.signal })
      result = run.result
      if (run.log) console.error('[dsh-video] ' + run.log.slice(-2000))
    }

    let text = readFileSync(reportPath, 'utf-8')
    const limit = Number(args.maxChars) > 0 ? Number(args.maxChars) : 45000
    let truncated = false
    if (text.length > limit) {
      text = text.slice(0, limit) + `\n\n…（报告共 ${text.length} 字符，已截断。完整文件：${reportPath}）`
      truncated = true
    }
    const kfDir = join(outdir, 'keyframes')
    const keyframes = existsSync(kfDir)
      ? readdirSync(kfDir).filter((f) => /\.(jpg|jpeg|png|webp)$/i.test(f)).sort().map((f) => ({
          t: Number.isFinite(parseFloat((f.match(/(\d+(?:\.\d+)?)/) || [0, '0'])[1]))
            ? parseFloat((f.match(/(\d+(?:\.\d+)?)/) || [0, '0'])[1])
            : 0,
          path: join(kfDir, f),
        }))
      : []

    const summary =
      `# video_watch · ${isUrl(args.path) ? args.path : args.path}\n` +
      `（${result.cached ? '缓存命中' : '本次新分析'}，耗时 ${((Date.now() - t0) / 1000).toFixed(1)}s` +
      `${truncated ? '，报告已截断' : ''}）\n\n` +
      text +
      (keyframes.length
        ? `\n\n---\n### 想"看"画面本身时\n` +
          `用 read_image 逐张读下面这些帧（OCR 只给文字，图形/箭头/示意图要靠看图）：\n` +
          keyframes.slice(0, 8).map((k) => `- \`${k.path}\``).join('\n') +
          (keyframes.length > 8 ? `\n- …共 ${keyframes.length} 张，完整列表见 ${reportPath}` : '')
        : '')

    return {
      ok: true,
      summary,
      reportPath,
      dataPath: join(outdir, 'data.json'),
      keyframes,
      elapsedMs: Date.now() - t0,
    }
  },
})

const frameTool = defineTool({
  name: 'video_frame',
  description:
    `[v${VERSION}] 从视频里抽指定时刻的帧存成图片文件，返回路径。支持本地文件和网络链接。` +
    '用于：拿到某几秒的确切画面交给视觉模型细看、或给用户看截图。不跑 OCR、不跑语音，很快。',
  parameters: {
    path: { type: 'string', required: true, description: '视频文件绝对路径，或网络视频链接' },
    times: { type: 'array', items: { type: 'number' }, required: true, description: '要抽的时刻（秒），如 [12.5, 60, 185]' },
  },
  output: {
    schema: COMMON_SHAPE,
    render: (_a, v) => [{ type: 'text', text: v.summary }],
  },
  async execute(args, exec) {
    assertVideo(args.path)
    if (!Array.isArray(args.times) || args.times.length === 0) throw new Error('times 需要非空数组，单位秒')
    if (args.times.length > 60) throw new Error('一次最多抽 60 帧')
    const t0 = Date.now()
    const outdir = join(cacheRoot(), 'frames', videoKey(args.path))
    mkdirSync(outdir, { recursive: true })
    const { result } = await runEngine(
      ['frames', args.path, '--times', args.times.join(','), '--out', outdir],
      { timeoutMs: 180000, signal: exec?.signal },
    )
    const keyframes = (result.frames || []).map((f) => ({ t: f.t, path: f.path }))
    const summary =
      `抽出 ${keyframes.length} 帧（请求 ${args.times.length} 个时刻）：\n` +
      keyframes.map((k) => `- ${k.t}s → \`${k.path}\``).join('\n')
    return { ok: true, summary, keyframes, elapsedMs: Date.now() - t0 }
  },
})

// ---------------------------------------------------------------- 插件入口
export const name = 'dsh-video'
export const inject = ['tools']

export function apply(ctx, config = {}) {
  const tools = [probeTool, watchTool, frameTool]
  for (const tool of tools) {
    ctx.effect(() => ctx.tools.register(tool), `dsh-video:${tool.name}`)
  }
  console.log(`[dsh-video] v${VERSION} 已注册 ${tools.length} 个工具：${tools.map((t) => t.name).join(', ')}`)
}
