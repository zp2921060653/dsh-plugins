// Loads the bundled agent skill from skills/wechat-selected-chat/SKILL.md.
// The frontmatter is intentionally parsed line by line: this file is kept in
// this repo and description / whenToUse stay single-line.
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
export const SKILL_NAME = 'wechat-selected-chat'
export const SKILL_DIR = join(HERE, '..', 'skills', SKILL_NAME)
export const SKILL_FILE = join(SKILL_DIR, 'SKILL.md')

const FRONTMATTER = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/

function field(frontmatter, key) {
  const match = new RegExp('^' + key + ':[ \\t]*(.*)$', 'm').exec(frontmatter)
  if (!match) return undefined
  let value = match[1].trim()
  if (
    value.length >= 2
    && ((value.startsWith('"') && value.endsWith('"'))
      || (value.startsWith("'") && value.endsWith("'")))
  ) {
    value = value.slice(1, -1)
  }
  return value || undefined
}

/** Read and parse the bundled SKILL.md. Returns null instead of failing plugin load. */
export function loadSkillDefinition() {
  let raw
  try {
    raw = readFileSync(SKILL_FILE, 'utf8')
  } catch {
    return null
  }
  const match = FRONTMATTER.exec(raw)
  if (!match) return null
  const name = field(match[1], 'name')
  const description = field(match[1], 'description')
  const whenToUse = field(match[1], 'whenToUse')
  const content = raw.slice(match[0].length).trim()
  if (!name || !description || !content) return null
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name)) return null
  return { name, description, whenToUse, content, source: SKILL_FILE }
}
