(function () {
  // Suggests accounts by name; the field itself always holds an e-mail address.
  var url = document.currentScript.getAttribute("data-url");

  document.querySelectorAll("[data-people-search]").forEach(function (input) {
    var list = document.createElement("datalist");
    list.id = input.id + "-people";
    input.after(list);
    input.setAttribute("list", list.id);

    var timer;
    var controller;
    input.addEventListener("input", function () {
      clearTimeout(timer);
      if (controller) controller.abort();
      var query = input.value.trim();
      if (query.length < 2) {
        list.replaceChildren();
        return;
      }
      timer = setTimeout(function () {
        controller = new AbortController();
        fetch(url + "?q=" + encodeURIComponent(query), {
          signal: controller.signal,
          headers: { Accept: "application/json" }
        })
          .then(function (response) { return response.ok ? response.json() : { people: [] }; })
          .then(function (data) {
            list.replaceChildren.apply(list, data.people.map(function (person) {
              var option = document.createElement("option");
              option.value = person.email;
              option.label = person.label;
              return option;
            }));
          })
          .catch(function () {});
      }, 200);
    });
  });
})();
