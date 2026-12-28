// Tailwind builds static/tailwind.css from the classes the dashboard uses.
// Run scripts/tailwind/build.sh after adding a utility class to dashboard.html or app/*.js.
module.exports = {
  content: ['./static/dashboard.html', './static/app/**/*.js'],
};
