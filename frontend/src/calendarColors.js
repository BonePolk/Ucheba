// Одна палитра для календаря и таймлайна Ameba.
export const calendarColors = {
  task: '#7f49b4', busy: '#326b94', sleep: '#42465d', meal: '#8a6737',
  break: '#367567', work: '#45513e', personal: '#454545',
};

export const calendarColorPresets = [
  { value: '#7f49b4', label: 'Фиолетовый' },
  { value: '#326b94', label: 'Синий' },
  { value: '#2f7f8f', label: 'Бирюзовый' },
  { value: '#367567', label: 'Изумрудный' },
  { value: '#4d7c42', label: 'Зелёный' },
  { value: '#8a6737', label: 'Охра' },
  { value: '#b56a2b', label: 'Оранжевый' },
  { value: '#a84444', label: 'Красный' },
  { value: '#a14674', label: 'Малиновый' },
  { value: '#5c5899', label: 'Индиго' },
  { value: '#42465d', label: 'Грифельный' },
  { value: '#5a5a5a', label: 'Серый' },
];

const HEX_COLOR_RE = /^#[0-9a-f]{6}$/i;
const SHORT_HEX_RE = /^#?([0-9a-f]{3})$/i;
const FULL_HEX_RE = /^#?([0-9a-f]{6})$/i;

export function normalizeEventColor(color) {
  if (typeof color !== 'string') return null;
  const trimmed = color.trim().toLowerCase();
  return HEX_COLOR_RE.test(trimmed) ? trimmed : null;
}

export function parseHexInput(raw, { allowShort = true } = {}) {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().toLowerCase();
  const full = FULL_HEX_RE.exec(trimmed);
  if (full) return `#${full[1]}`;
  if (allowShort) {
    const short = SHORT_HEX_RE.exec(trimmed);
    if (short) {
      const [r, g, b] = short[1];
      return `#${r}${r}${g}${g}${b}${b}`;
    }
  }
  return null;
}

export function hexToRgb(hex) {
  const normalized = normalizeEventColor(hex) ?? calendarColors.busy;
  return {
    r: parseInt(normalized.slice(1, 3), 16),
    g: parseInt(normalized.slice(3, 5), 16),
    b: parseInt(normalized.slice(5, 7), 16),
  };
}

export function rgbToHex(r, g, b) {
  const toHex = (value) => Math.max(0, Math.min(255, Math.round(Number(value) || 0)))
    .toString(16)
    .padStart(2, '0');
  return `#${toHex(r)}${toHex(g)}${toHex(b)}`;
}

export function rgbToHsv(r, g, b) {
  const rn = Math.max(0, Math.min(255, r)) / 255;
  const gn = Math.max(0, Math.min(255, g)) / 255;
  const bn = Math.max(0, Math.min(255, b)) / 255;
  const max = Math.max(rn, gn, bn);
  const min = Math.min(rn, gn, bn);
  const delta = max - min;
  let h = 0;
  if (delta !== 0) {
    if (max === rn) h = 60 * (((gn - bn) / delta) % 6);
    else if (max === gn) h = 60 * ((bn - rn) / delta + 2);
    else h = 60 * ((rn - gn) / delta + 4);
  }
  if (h < 0) h += 360;
  const s = max === 0 ? 0 : (delta / max) * 100;
  const v = max * 100;
  return { h, s, v };
}

export function hsvToRgb(h, s, v) {
  const hh = ((h % 360) + 360) % 360;
  const sn = Math.max(0, Math.min(100, s)) / 100;
  const vn = Math.max(0, Math.min(100, v)) / 100;
  const c = vn * sn;
  const x = c * (1 - Math.abs(((hh / 60) % 2) - 1));
  const m = vn - c;
  let r = 0;
  let g = 0;
  let b = 0;
  if (hh < 60) [r, g, b] = [c, x, 0];
  else if (hh < 120) [r, g, b] = [x, c, 0];
  else if (hh < 180) [r, g, b] = [0, c, x];
  else if (hh < 240) [r, g, b] = [0, x, c];
  else if (hh < 300) [r, g, b] = [x, 0, c];
  else [r, g, b] = [c, 0, x];
  return {
    r: Math.round((r + m) * 255),
    g: Math.round((g + m) * 255),
    b: Math.round((b + m) * 255),
  };
}

export function hexToHsv(hex) {
  const { r, g, b } = hexToRgb(hex);
  return rgbToHsv(r, g, b);
}

export function hsvToHex(h, s, v) {
  const { r, g, b } = hsvToRgb(h, s, v);
  return rgbToHex(r, g, b);
}

export function calendarEventColor(eventOrKind, customColor = null) {
  const kind = typeof eventOrKind === 'string' ? eventOrKind : eventOrKind?.kind;
  const raw = typeof eventOrKind === 'string' ? customColor : eventOrKind?.color;
  return normalizeEventColor(raw) ?? calendarColors[kind] ?? calendarColors.busy;
}

export function calendarBlockColor(kind, temporary = false, customColor = null) {
  const color = calendarEventColor(kind, customColor);
  return temporary && kind !== 'task' ? `${color}80` : color;
}

function relativeLuminance(hexColor) {
  const normalized = normalizeEventColor(hexColor);
  if (!normalized) return 0;
  const channels = [1, 3, 5].map((offset) => {
    const value = parseInt(normalized.slice(offset, offset + 2), 16) / 255;
    return value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
}

export function calendarTextColor(hexColor) {
  return relativeLuminance(hexColor) > 0.42 ? '#111111' : '#F4F4F4';
}

export function calendarWorkStyle(customColor) {
  const color = normalizeEventColor(customColor);
  if (!color) return {};
  return {
    borderLeftColor: color,
    background: `${color}24`,
    color: relativeLuminance(color) > 0.12 ? color : '#D6D6D6',
  };
}
