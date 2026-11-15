// Tailwind builds blast/static/tailwind.css from the classes the dashboard uses.
// Run scripts/tailwind/build.sh after adding a utility class to dashboard.html or app/*.js.
module.exports = {
  content: ['./blast/static/dashboard.html', './blast/static/app/**/*.js'],
};
