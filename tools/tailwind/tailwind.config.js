/** Tailwind 构建期预编译配置（替代原先 451KB 的 Play CDN 运行时 JIT）
 *
 * 原先 layout.html 加载 /static/vendor/tailwind.min.js（Tailwind 3.4.16 Play CDN），
 * 浏览器要在运行时扫描 DOM 并即时生成 CSS，首屏阻塞且体积大。
 * 现在改为构建期用 Tailwind CLI 扫描模板 / JS / 运行时收集的类名，产出
 * static/css/tailwind.build.css，页面直接 <link> 引入。
 *
 * 在仓库根目录执行（改完模板或 JS 里的 class 后需重新生成）：
 *   cd tools/tailwind && npm install
 *   cd ../.. && npx tailwindcss -c tools/tailwind/tailwind.config.js \
 *       -i tools/tailwind/input.css -o static/css/tailwind.build.css --minify
 *
 * runtime-classes.txt：线上各页面运行后 DOM 里实际出现过的 class 列表（去重），
 * 用于覆盖 JS 动态拼接 / 后端数据驱动的类名，防止静态扫描漏掉。
 */
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    './templates/**/*.html',
    './static/js/**/*.js',
    './tools/tailwind/runtime-classes.txt',
  ],
  darkMode: 'class',
  theme: {
    extend: {
      colors: {
        apple: {
          bgLight: '#F2F2F7',
          bgDark: '#000000',
          cardLight: '#FFFFFF',
          cardDark: '#1C1C1E',
          hoverDark: '#2C2C2E',
          activeDark: '#3A3A3C',
          borderLight: '#E5E5EA',
          borderDark: '#38383A',
        },
        brand: {
          50: '#eef6f0',
          100: '#e3f0e6',
          200: '#c6e3d1',
          300: '#9dd3b2',
          400: '#3aa76c',
          500: '#14663d',
          600: '#0e4d2e',
          700: '#0a3a23',
          800: '#082e1c',
          900: '#062417',
        },
      },
    },
  },
  plugins: [],
};
