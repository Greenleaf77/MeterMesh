/*!
 * Heat palette values from tipsai/claude-wrapped-2026.
 * Copyright (c) 2026 tipsai
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

const palettes = {
  indigoLime: ["#1b1b1b", "#3c2ee4", "#7fb8f0", "#7aa326", "#e2f4ac"],
  blobs: ["#1b1b1b", "#2f9f4c", "#ea4b3f", "#7d6bff", "#a4f5f1"],
  ribbon: ["#1b1b1b", "#d8433c", "#2db45a", "#3ec8e8", "#4a63ff"],
  globe: ["#1b1b1b", "#2e8f3e", "#e24b3f", "#8f7dff", "#94f2e8"],
  haze: ["#1b1b1b", "#271d58", "#4636a8", "#7563e3", "#b4a8ff"],
  ember: ["#1b1b1b", "#5a1e14", "#d9502f", "#f0a04b", "#ffe6b8"],
  mint: ["#1b1b1b", "#14514a", "#2fb4a0", "#8fe8c8", "#e8fff4"],
  portal: ["#1b1b1b", "#2c8a3c", "#e2453c", "#8a5cff", "#d4c7ff"],
  party: ["#1b1b1b", "#2e9e48", "#e8483f", "#6a6cff", "#c4f4ff"]
};
const shapes = { indigoLime: 0.95, blobs: 0.05, ribbon: 0.60, globe: 0.82, haze: 0.28, ember: 0.15, mint: 0.48, portal: 1, party: 0.7 };

const rgbPalettes = Object.fromEntries(Object.entries(palettes).map(([name, colors]) => [
  name, colors.flatMap((hex) => [1, 3, 5].map((start) => parseInt(hex.slice(start, start + 2), 16) / 255))
]));

const vertexSource = `
attribute vec2 a_position;
void main() { gl_Position = vec4(a_position, 0., 1.); }`;

const fragmentSource = `
precision mediump float;
uniform vec2 u_size;
uniform float u_time, u_shape;
uniform vec3 u_palette[5];

float blob(vec2 point, vec2 center, vec2 squash) {
  vec2 delta = (point - center) * squash;
  return exp(-dot(delta, delta) * 9.0);
}

vec3 heat(float level) {
  float band = clamp(level, 0., .999) * 4.;
  if (band < 1.) return mix(u_palette[0], u_palette[1], band);
  if (band < 2.) return mix(u_palette[1], u_palette[2], band - 1.);
  if (band < 3.) return mix(u_palette[2], u_palette[3], band - 2.);
  return mix(u_palette[3], u_palette[4], band - 3.);
}

void main() {
  vec2 point = (2. * gl_FragCoord.xy - u_size) / u_size.y;
  float time = u_time * .22;
  vec2 drift = vec2(sin(time), cos(time * .83)) * .13;
  vec2 bend = vec2(sin(point.y * 6. + time), cos(point.x * 7. - time)) * .045;
  vec2 wave = point + bend;
  float pools = .8 * blob(wave, vec2(-.47, .56) + drift, vec2(.77, 1.)) +
    .88 * blob(wave, vec2(.56, -.64) + drift.yx, vec2(.78, 1.));
  vec2 ringPoint = wave - vec2(.50, .53) - drift;
  float ring = exp(-26. * abs(length(ringPoint * vec2(1., .86)) - .54));
  float echo = exp(-33. * abs(length(ringPoint) - .66));
  float ribbon = exp(-11. * abs(wave.x + .43 * sin(wave.y * 2.6 + time * .8)));
  float edges = smoothstep(.24, .92, length(point * vec2(1.2, .94)));
  float field = mix(pools, .68 * ring + .24 * echo + .38 * ribbon, u_shape) * edges;
  float contours = .03 * sin(field * 105. + 1.5 * sin(point.y * 6.)) * smoothstep(.10, .25, field);
  vec3 color = heat(field + contours);
  gl_FragColor = vec4(mix(u_palette[0], color, .80), 1.);
}`;

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  if (!shader) throw new Error("Shader unavailable");
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    gl.deleteShader(shader);
    throw new Error("Shader compilation failed");
  }
  return shader;
}

function webglRenderer(canvas) {
  const gl = canvas.getContext("webgl", {
    alpha: false, antialias: false, depth: false, preserveDrawingBuffer: true
  });
  if (!gl) return null;
  const release = () => gl.getExtension("WEBGL_lose_context")?.loseContext();
  try {
    const vertex = compile(gl, gl.VERTEX_SHADER, vertexSource);
    const fragment = compile(gl, gl.FRAGMENT_SHADER, fragmentSource);
    const program = gl.createProgram();
    gl.attachShader(program, vertex);
    gl.attachShader(program, fragment);
    gl.linkProgram(program);
    gl.deleteShader(vertex);
    gl.deleteShader(fragment);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error("Shader link failed");
    gl.useProgram(program);

    const vertices = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vertices);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
    const position = gl.getAttribLocation(program, "a_position");
    gl.enableVertexAttribArray(position);
    gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0);
    const size = gl.getUniformLocation(program, "u_size");
    const time = gl.getUniformLocation(program, "u_time");
    const shape = gl.getUniformLocation(program, "u_shape");
    const palette = gl.getUniformLocation(program, "u_palette[0]");

    return {
      draw(seconds, colors, style) {
        gl.viewport(0, 0, canvas.width, canvas.height);
        gl.uniform2f(size, canvas.width, canvas.height);
        gl.uniform1f(time, seconds);
        gl.uniform1f(shape, style);
        gl.uniform3fv(palette, colors);
        gl.drawArrays(gl.TRIANGLES, 0, 3);
      },
      destroy() {
        gl.deleteBuffer(vertices);
        gl.deleteProgram(program);
        release();
      }
    };
  } catch {
    release();
    return null;
  }
}

function canvasRenderer(canvas) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  function color(colors, index, alpha = 1) {
    const [r, g, b] = colors.slice(index * 3, index * 3 + 3).map((value) => Math.round(value * 255));
    return `rgba(${r},${g},${b},${alpha})`;
  }
  return {
    draw(seconds, colors, shape) {
      const { width, height } = canvas;
      const shift = Math.sin(seconds * 0.24) * height * 0.05;
      ctx.fillStyle = color(colors, 0);
      ctx.fillRect(0, 0, width, height);
      for (const [x, y, angle] of [[width * 0.87 + shift, height * 0.17, 1], [width * 0.05 - shift, height * 0.83, -1]]) {
        const radius = height * (0.36 + shape * 0.08);
        const gradient = ctx.createRadialGradient(x, y, 0, x, y, radius);
        gradient.addColorStop(0, color(colors, 4, 0.5));
        gradient.addColorStop(0.19, color(colors, 3, 0.57));
        gradient.addColorStop(0.46, color(colors, 2, 0.53));
        gradient.addColorStop(0.73, color(colors, 1, 0.34));
        gradient.addColorStop(1, color(colors, 1, 0));
        ctx.fillStyle = gradient;
        ctx.fillRect(0, 0, width, height);
        if (shape > 0.35) {
          ctx.strokeStyle = color(colors, 3, shape * 0.21);
          ctx.lineWidth = Math.max(1, height * 0.003);
          ctx.beginPath();
          ctx.ellipse(x, y, radius * 0.83, radius * 0.44, angle + Math.sin(seconds * 0.2) * 0.1, 0, 2 * Math.PI);
          ctx.stroke();
        }
      }
    },
    destroy() {}
  };
}

export function mountWrappedBackground(host, reduceMotion) {
  const surface = document.createElement("canvas");
  host.append(surface);
  const gl = webglRenderer(surface);
  let renderer = gl;
  let canvas = surface;
  let frame = 0;
  let started = performance.now();
  let transitionStart = started;
  let name = "indigoLime";
  let from = rgbPalettes[name];
  let fromShape = shapes[name];

  function state(now) {
    const progress = reduceMotion ? 1 : Math.max(0, Math.min(1, (now - transitionStart) / 600));
    const eased = progress * progress * (3 - 2 * progress);
    return {
      colors: from.map((color, index) => color + (rgbPalettes[name][index] - color) * eased),
      shape: fromShape + (shapes[name] - fromShape) * eased
    };
  }

  function draw(now) {
    if (!renderer) return;
    const { colors, shape } = state(now);
    renderer.draw(reduceMotion ? 0 : (now - started) / 1000, colors, shape);
  }

  function resize() {
    const ratio = Math.min(window.devicePixelRatio || 1, 1.3, 900 / Math.max(1, host.clientHeight));
    canvas.width = Math.max(1, Math.round(host.clientWidth * ratio));
    canvas.height = Math.max(1, Math.round(host.clientHeight * ratio));
    draw(performance.now());
  }

  function fallback(event) {
    event?.preventDefault();
    if (!gl && canvas !== surface) return;
    canvas = document.createElement("canvas");
    surface.replaceWith(canvas);
    renderer = canvasRenderer(canvas);
    resize();
  }

  function tick(now) {
    draw(now);
    frame = requestAnimationFrame(tick);
  }

  if (!gl) fallback();
  else surface.addEventListener("webglcontextlost", fallback, { once: true });
  const observer = new ResizeObserver(resize);
  observer.observe(host);
  resize();
  if (!reduceMotion) frame = requestAnimationFrame(tick);

  return {
    renderStatic(next = name) {
      if (!Object.hasOwn(rgbPalettes, next)) throw new Error("Unknown Wrapped palette.");
      name = next;
      from = rgbPalettes[name];
      fromShape = shapes[name];
      if (!renderer) return false;
      renderer.draw(0, from, fromShape);
      return true;
    },
    setPalette(next) {
      if (next === name || !Object.hasOwn(rgbPalettes, next)) return;
      const now = performance.now();
      const current = state(now);
      from = current.colors;
      fromShape = current.shape;
      name = next;
      transitionStart = now;
      if (reduceMotion) draw(now);
    },
    setReducedMotion(next) {
      if (next === reduceMotion) return;
      reduceMotion = next;
      if (next) {
        cancelAnimationFrame(frame);
        draw(performance.now());
      } else {
        from = rgbPalettes[name];
        fromShape = shapes[name];
        started = performance.now();
        frame = requestAnimationFrame(tick);
      }
    },
    destroy() {
      cancelAnimationFrame(frame);
      observer.disconnect();
      surface.removeEventListener("webglcontextlost", fallback);
      gl?.destroy();
      if (renderer !== gl) renderer?.destroy();
      canvas.remove();
      canvas.width = 0;
      canvas.height = 0;
    }
  };
}
