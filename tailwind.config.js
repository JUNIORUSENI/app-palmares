/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ['./templates/**/*.html', './apps/**/*.py'],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          'ui-sans-serif',
          'system-ui',
          '-apple-system',
          'BlinkMacSystemFont',
          '"Segoe UI"',
          'Roboto',
          '"Helvetica Neue"',
          'Arial',
          'sans-serif',
        ],
      },
      colors: {
        sidebar: '#0f172a',
        accent: '#3b82f6',
      },
    },
  },
  plugins: [],
};
