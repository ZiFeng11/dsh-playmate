// 切句 + 清理：抄自 ChAr11eG/dsh-realtime-voice 的 host/text.mjs（MIT，2026-12-16）
// 只拿了切句和 cleanSpeech 这几段；原文见 github.com/ChAr11eG/dsh-realtime-voice
// 目的：回答还在往外吐字的时候就先切首句交给 TTS，不用等整段说完。

const FIRST_TOKENS = new Set('.!?,;:\n-。、，！？；：')
const NEXT_HARD = new Set('.!?;\n。！？；')
const NEXT_SOFT = new Set(',，、：')
const ALNUM = /[\p{L}\p{N}]/u

const isHan = (char) => char >= '㐀' && char <= '鿿'
const isAscii = (char) => char.charCodeAt(0) < 128

// ASCII 标点只在后面有空白 / 到结尾时才算断句（12.5 / twenty-five 不切）
function asciiHold(text, char, end) {
  return isAscii(char) && char !== '\n' && (end === text.length || !/\s/.test(text[end]))
}

/** 第一句的结尾位置（权重 ≥ minWeight 才切），没有就返回 null */
export function firstPhrase(text, maxLen = 120, minWeight = 10) {
  let weight = 0
  let count = 0
  let end = 0
  for (const char of text) {
    if (++count > maxLen) break
    end += char.length
    if (ALNUM.test(char)) weight += isHan(char) ? 2.5 : 1
    if (FIRST_TOKENS.has(char) && weight >= minWeight) {
      if (asciiHold(text, char, end)) continue
      return end
    }
  }
  return null
}

/** 后续句子的结尾位置：硬标点 ≥10、软标点 ≥40、到 force 字强制断 */
export function nextPhrase(text, force = 200) {
  let weight = 0
  let count = 0
  let end = 0
  for (const char of text) {
    end += char.length
    if (ALNUM.test(char)) weight += isHan(char) ? 2.5 : 1
    if ((NEXT_HARD.has(char) && weight >= 10) || (NEXT_SOFT.has(char) && weight >= 40)) {
      if (!asciiHold(text, char, end)) return end
    }
    if (++count >= force) return end
  }
  return null
}

/** 去掉完整的 <think>…</think> 和没闭合的尾巴 */
export function stripThink(text) {
  return String(text ?? '').replace(/<think>[\s\S]*?<\/think>/g, '').replace(/<think>[\s\S]*$/, '')
}

/** 念的时候用的干净文本：去 markdown / 链接 / emoji，中文之间不留空格 */
export function cleanSpeech(text) {
  return stripThink(text)
    .replace(/https?:\/\/\S+|www\.\S+/g, '')
    .replace(/[*_#`]/g, '')
    .replace(/[\p{Extended_Pictographic}\u200d\ufe0f]/gu, '')
    .replace(/\s+/g, ' ')
    .replace(/(?<=[㐀-鿿])\s+(?=[㐀-鿿])|(?<=[，。！？；：、）」』])\s+|\s+(?=[，。！？；：、（「『])/g, '')
    .trim()
}
