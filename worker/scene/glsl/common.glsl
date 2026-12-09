// Shared by every fragment program. Written in the subset GLSL ES 3.00 and GLSL 3.30 share.
const vec3 LUMA = vec3(0.2126, 0.7152, 0.0722);
float luma(vec3 c) { return dot(c, LUMA); }

// Catmull-Rom in 9 bilinear taps. Sharper than bilinear, no blocks on a 2x upscale.
vec3 catrom(sampler2D tex, vec2 uv, vec2 size) {
  vec2 sp = uv * size;
  vec2 t1 = floor(sp - 0.5) + 0.5;
  vec2 f = sp - t1;
  vec2 w0 = f * (-0.5 + f * (1.0 - 0.5 * f));
  vec2 w1 = 1.0 + f * f * (-2.5 + 1.5 * f);
  vec2 w2 = f * (0.5 + f * (2.0 - 1.5 * f));
  vec2 w3 = f * f * (-0.5 + 0.5 * f);
  vec2 w12 = w1 + w2;
  vec2 o12 = w2 / w12;
  vec2 t0 = (t1 - 1.0) / size;
  vec2 t3 = (t1 + 2.0) / size;
  vec2 t12 = (t1 + o12) / size;
  vec3 r = vec3(0.0);
  r += textureLod(tex, vec2(t0.x, t0.y), 0.0).rgb * w0.x * w0.y;
  r += textureLod(tex, vec2(t12.x, t0.y), 0.0).rgb * w12.x * w0.y;
  r += textureLod(tex, vec2(t3.x, t0.y), 0.0).rgb * w3.x * w0.y;
  r += textureLod(tex, vec2(t0.x, t12.y), 0.0).rgb * w0.x * w12.y;
  r += textureLod(tex, vec2(t12.x, t12.y), 0.0).rgb * w12.x * w12.y;
  r += textureLod(tex, vec2(t3.x, t12.y), 0.0).rgb * w3.x * w12.y;
  r += textureLod(tex, vec2(t0.x, t3.y), 0.0).rgb * w0.x * w3.y;
  r += textureLod(tex, vec2(t12.x, t3.y), 0.0).rgb * w12.x * w3.y;
  r += textureLod(tex, vec2(t3.x, t3.y), 0.0).rgb * w3.x * w3.y;
  return r;
}

// Cubic B-spline over one mip level, 4 bilinear taps. A smooth blur at any radius, no diamond pattern.
vec4 bspline(sampler2D tex, vec2 uv, vec2 size, float lod) {
  vec2 s = size / pow(2.0, floor(lod));
  vec2 sp = uv * s - 0.5;
  vec2 fl = floor(sp);
  vec2 f = sp - fl;
  vec2 w0 = (1.0 - f) * (1.0 - f) * (1.0 - f) / 6.0;
  vec2 w1 = (4.0 + 3.0 * f * f * (f - 2.0)) / 6.0;
  vec2 w2 = (1.0 + 3.0 * f * (1.0 + f - f * f)) / 6.0;
  vec2 w3 = f * f * f / 6.0;
  vec2 g0 = w0 + w1;
  vec2 g1 = w2 + w3;
  vec2 h0 = (fl + 0.5 - 1.0 + w1 / g0) / s;
  vec2 h1 = (fl + 0.5 + 1.0 + w3 / g1) / s;
  float l = floor(lod);
  vec4 r = textureLod(tex, h0, l) * g0.x * g0.y
         + textureLod(tex, vec2(h1.x, h0.y), l) * g1.x * g0.y
         + textureLod(tex, vec2(h0.x, h1.y), l) * g0.x * g1.y
         + textureLod(tex, h1, l) * g1.x * g1.y;
  return r;
}

// A true gaussian of sigma sig texels: 32 taps on a golden-angle spiral, with radii drawn from the
// gaussian's own distribution, so all taps weigh the same and no grid can form. Each tap reads a mip
// about a third of sigma wide, so the taps overlap. A held blurred plate stays smooth at any radius.
// The taps are constants: (cos, sin)(i * 2.39996323) * sqrt(-2 ln(1 - (i + .5) / 32 * .985)), so a software
// rasteriser pays no log, root or sine per tap.
const vec2 GTAP[32] = vec2[32](
  vec2(0.1761266, 0.0000000), vec2(-0.2267257, 0.2076993), vec2(0.0349867, -0.3986558), vec2(0.2905146, 0.3789249),
  vec2(-0.5377263, -0.0951162), vec2(0.5139056, -0.3269047), vec2(-0.1734659, 0.6452844), vec2(-0.3339471, -0.6429948),
  vec2(0.7316157, 0.2671849), vec2(-0.7688280, 0.3173610), vec2(0.3745149, -0.8003167), vec2(0.2797725, 0.8919588),
  vec2(-0.8527946, -0.4942119), vec2(1.0122421, -0.2225386), vec2(-0.6253765, 0.8895338), vec2(-0.1463424, -1.1293139),
  vec2(0.9105774, 0.7674356), vec2(-1.2428395, 0.0513953), vec2(0.9202228, -0.9157446), vec2(-0.0625507, 1.3527162),
  vec2(-0.9047398, -1.0841807), vec2(1.4593366, 0.1963517), vec2(-1.2607776, 0.8772162), vec2(0.3518603, -1.5640544),
  vec2(0.8328323, 1.4534034), vec2(-1.6702060, -0.5328413), vec2(1.6695498, -0.7713743), vec2(-0.7473953, 1.7858628),
  vec2(-0.6932462, -1.9274012), vec2(1.9338812, 1.0163938), vec2(-2.2858434, 0.6025410), vec2(1.4296176, -2.2233838));
vec4 gauss(sampler2D tex, vec2 uv, vec2 size, float sig) {
  float lod = max(log2(max(sig, 1.0)) - 1.6, 0.0);
  vec2 st = sig / size;
  vec4 r = vec4(0.0);
  for (int i = 0; i < 32; i++) r += textureLod(tex, uv + GTAP[i] * st, lod);
  return r / 32.0;
}

// A piecewise ramp through up to 7 stops: the palettes of the re-renders, as finish.py draws them.
vec3 ramp3(float t, vec3 a, vec3 b, vec3 c, float tb) {
  return t < tb ? mix(a, b, t / tb) : mix(b, c, (t - tb) / (1.0 - tb));
}
vec3 ramp4(float t, vec3 a, vec3 b, vec3 c, vec3 d, float tb, float tc) {
  if (t < tb) return mix(a, b, t / tb);
  if (t < tc) return mix(b, c, (t - tb) / (tc - tb));
  return mix(c, d, (t - tc) / (1.0 - tc));
}
vec3 iron(float t) {      // thermal, iron palette: 7 stops
  const vec3 s0 = vec3(6.0, 2.0, 24.0) / 255.0, s1 = vec3(40.0, 6.0, 110.0) / 255.0, s2 = vec3(140.0, 10.0, 140.0) / 255.0;
  const vec3 s3 = vec3(222.0, 40.0, 60.0) / 255.0, s4 = vec3(255.0, 120.0, 10.0) / 255.0, s5 = vec3(255.0, 214.0, 40.0) / 255.0;
  const vec3 s6 = vec3(255.0, 255.0, 228.0) / 255.0;
  if (t < 0.18) return mix(s0, s1, t / 0.18);
  if (t < 0.38) return mix(s1, s2, (t - 0.18) / 0.20);
  if (t < 0.56) return mix(s2, s3, (t - 0.38) / 0.18);
  if (t < 0.72) return mix(s3, s4, (t - 0.56) / 0.16);
  if (t < 0.88) return mix(s4, s5, (t - 0.72) / 0.16);
  return mix(s5, s6, (t - 0.88) / 0.12);
}

// An integer hash: the same bits on every driver, so static and seeded patterns match across tiers.
uint hash3(uvec3 v) {
  uint h = v.x * 0x9E3779B1u ^ v.y * 0x85EBCA77u ^ v.z * 0xC2B2AE3Du;
  h ^= h >> 15; h *= 0x2C1B3C6Du; h ^= h >> 12; h *= 0x297A2D39u; h ^= h >> 15;
  return h;
}
// Black and white blocks of `cell` pixels that move down `scroll` pixels: one bit a block.
float static_bit(vec2 px, float cell, float scroll, float seed) {
  vec2 c = floor(vec2(px.x, px.y - scroll) / cell);
  return float(hash3(uvec3(uint(int(c.x) + 65536), uint(int(c.y) + 1048576), uint(int(seed)))) >> 31);
}

// ---- light, colour and glitch maths (opt-in modes 16..19 and 27..41; nothing above reads them)
float hashf(uvec3 v) { return float(hash3(v) & 0xFFFFFFu) / 16777215.0; }
// value noise and four octaves of it, on an integer hash: the same on every driver
float vnoise(vec2 p, uint seed) {
  vec2 i = floor(p), f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  uvec2 c = uvec2(ivec2(i) + 32768);
  float a = hashf(uvec3(c, seed)), b = hashf(uvec3(c + uvec2(1u, 0u), seed));
  float d = hashf(uvec3(c + uvec2(0u, 1u), seed)), e = hashf(uvec3(c + uvec2(1u, 1u), seed));
  return mix(mix(a, b, u.x), mix(d, e, u.x), u.y);
}
float fbm(vec2 p, uint seed) {
  float s = 0.0, a = 0.5;
  for (int i = 0; i < 4; i++) { s += a * vnoise(p, seed + uint(i) * 7919u); p = p * 2.03 + 17.1; a *= 0.5; }
  return s / 0.9375;
}
float hue_of(vec3 c) {
  float mx = max(c.r, max(c.g, c.b)), mn = min(c.r, min(c.g, c.b)), d = mx - mn;
  if (d < 1e-5) return 0.0;
  float h = mx == c.r ? mod((c.g - c.b) / d, 6.0) : mx == c.g ? (c.b - c.r) / d + 2.0 : (c.r - c.g) / d + 4.0;
  return h / 6.0;
}
// one band of hue kept, the rest of the world drained to its light
vec3 keep_hue(vec3 c, vec3 key, float width) {
  float d = abs(hue_of(c) - hue_of(key));
  d = min(d, 1.0 - d);
  float chroma = max(c.r, max(c.g, c.b)) - min(c.r, min(c.g, c.b));
  // the chroma gate opens as the band widens past every hue, so a bloom ends on the picture's own colour (pale skin
  // under a cool key stayed grey-cyan when the gate held to the end)
  float open = smoothstep(0.5, 1.0, width);
  float keep = (1.0 - smoothstep(width * 0.6, width, d)) * mix(smoothstep(0.05, 0.14, chroma), 1.0, open);
  return mix(vec3(luma(c)), c, keep);
}
// light that leaked in round the gate: two warm blooms sliding along the frame's edges. q is 0..1 of the frame,
// t the leak's own clock, tint its hottest colour. Returns light to be screened on.
vec3 light_leak(vec2 q, float aspect, float t, float seed, vec3 tint) {
  vec3 acc = vec3(0.0);
  for (int i = 0; i < 2; i++) {
    float fi = float(i);
    float side = mod(floor(seed * 3.7 + fi), 2.0);
    vec2 c = vec2(side, 0.15 + 0.7 * fract(seed * 0.61 + fi * 0.43) + 0.28 * sin(t * (0.9 + 0.35 * fi) + seed * 5.0 + fi));
    vec2 d = (q - c) * vec2(aspect, 1.0);
    float r = 0.42 + 0.18 * sin(t * 0.7 + fi * 2.0 + seed);
    float n = fbm(q * vec2(2.2, 1.4) + vec2(t * 0.15, fi * 3.1), uint(seed * 977.0) + uint(i));
    float g = exp(-dot(d, d) / (r * r)) * (0.65 + 0.7 * n);
    vec3 warm = mix(vec3(1.0, 0.18, 0.04), tint, smoothstep(0.25, 0.85, g));
    acc += warm * g;
  }
  return clamp(acc, 0.0, 1.0);
}
// a frame burning through from a point: the front eats in with ragged edges, white-hot behind it, orange on it,
// charred just ahead of it. p runs 0 (nothing) to 1 (the frame gone).
vec3 film_burn(vec3 c, vec2 q, float aspect, vec2 origin, float p, float seed) {
  float n = fbm(q * vec2(4.0 * aspect, 4.0), uint(seed * 613.0));
  float d = length((q - origin) * vec2(aspect, 1.0));
  float front = d + 0.42 * (n - 0.5) - p * 1.3 + 0.12;
  float hot = 1.0 - smoothstep(-0.02, 0.10, front);
  vec3 fire = mix(vec3(0.95, 0.30, 0.04), vec3(1.0, 0.97, 0.88), smoothstep(-0.03, -0.30, front));
  float char_ = smoothstep(0.24, 0.08, front) * (1.0 - hot);
  c *= 1.0 - 0.75 * char_;
  c += vec3(0.6, 0.18, 0.02) * char_ * smoothstep(0.16, 0.10, front);
  return mix(c, fire, hot);
}
// an anamorphic streak and its rainbow ghost, thrown by a light at s (0..1 of the frame)
vec3 prism(vec2 q, float aspect, vec2 s, float amt) {
  vec2 d = (q - s) * vec2(aspect, 1.0);
  float streak = exp(-abs(d.y) * 160.0) * exp(-abs(d.x) * 1.6);
  float core = exp(-dot(d, d) * 90.0);
  vec2 g = (q - (1.0 - s)) * vec2(aspect, 1.0);
  float r = length(g);
  float ring = exp(-pow((r - 0.11) * 38.0, 2.0));
  vec3 rainbow = 0.5 + 0.5 * cos(6.2831853 * (r * 7.0 + vec3(0.0, 0.33, 0.67)));
  return amt * (vec3(0.55, 0.75, 1.0) * streak * 0.9 + vec3(1.0, 0.95, 0.85) * core + rainbow * ring * 0.35);
}

// Treatments shared by shot.treat and flash, the same maths in both.
// 0 none, 1 neg, 2 threshold, 3 burn, 4 mono, 5 tint, 6 complement, 7 posterise, 8 halftone, 9 solarise,
// 14 thermal, 15 night vision (its noise and vignette are added by the caller, which knows the frame)
vec3 sat(vec3 c, float s) { return mix(vec3(luma(c)), c, s); }
vec3 treat(vec3 c, int mode, vec3 tc, bool has_c, float th, vec2 px) {
  if (mode == 1) { c = 1.0 - c; if (has_c) c *= tc; }
  else if (mode == 2) { c = luma(c) > th ? vec3(1.0) : (has_c ? tc : vec3(0.0)); }
  else if (mode == 3) {
    float b = smoothstep(th - 0.15, th + 0.15, luma(c));
    c = mix(clamp(sat(c, 3.0), 0.0, 1.0), vec3(1.0), b);
  }
  else if (mode == 4) { c = vec3(luma(c)); if (has_c) c *= tc; }
  else if (mode == 5) { c = has_c ? tc * (0.25 + 0.75 * luma(c)) : c; }
  else if (mode == 6) { float m = max(c.r, max(c.g, c.b)) + min(c.r, min(c.g, c.b)); c = m - c; }
  else if (mode == 7) { float n = max(th * 12.0, 2.0); c = floor(c * n + 0.5) / n; }
  else if (mode == 8) {
    float pitch = 9.0;
    mat2 r = mat2(0.7071, -0.7071, 0.7071, 0.7071);
    vec2 q = r * px / pitch;
    vec2 g = fract(q) - 0.5;
    float l = luma(c);
    float d = length(g) - sqrt(max(1.0 - l, 0.0)) * 0.62;
    float dot_ = 1.0 - smoothstep(-0.08, 0.08, d);
    c = mix(vec3(1.0), has_c ? tc : vec3(0.0), dot_);
  }
  else if (mode == 9) {
    c = pow(sin(3.14159265 * min(pow(max(c, vec3(0.0)), vec3(0.85)), vec3(1.0))), vec3(0.9));
    c = clamp((sat(c, 1.35) - 0.5) * 1.08 + 0.5, 0.0, 1.0);
  }
  else if (mode == 14) { c = iron(pow(clamp((luma(c) - 0.04) / 0.92, 0.0, 1.0), 0.85)); }
  else if (mode == 16) { c = keep_hue(c, has_c ? tc : vec3(0.88, 0.12, 0.12), th); }
  else if (mode == 15) {
    float y = min(1.0, 1.15 * pow(max(luma(c), 0.0), 0.62));
    c = ramp4(y, vec3(2.0, 10.0, 4.0) / 255.0, vec3(40.0, 170.0, 60.0) / 255.0, vec3(150.0, 250.0, 140.0) / 255.0,
              vec3(225.0, 255.0, 220.0) / 255.0, 0.5, 0.85);
  }
  return c;
}

