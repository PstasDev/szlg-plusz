(function () {
  // Suggests accounts by name; the field itself always holds an e-mail address.
  var url = document.currentScript.getAttribute("data-url");

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function personOption(person, id) {
    var option = element("li");
    option.id = id;
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", "false");
    option.dataset.email = person.email;
    var row = element("span", "person");
    var avatar = element("span", "avatar avatar-picture");
    avatar.setAttribute("aria-hidden", "true");
    var picture = element("img", "avatar-image");
    picture.setAttribute("data-avatar-image", "");
    picture.alt = "";
    picture.referrerPolicy = "no-referrer";
    picture.src = person.picture;
    avatar.append(
      element("span", "avatar-initials", person.name.slice(0, 1).toUpperCase()),
      picture
    );
    var text = element("span", "person-text");
    text.append(
      element("strong", "", person.name),
      element("small", "", [person.detail, person.email].filter(Boolean).join(" · "))
    );
    row.append(avatar, text);
    option.append(row);
    return option;
  }

  document.querySelectorAll("[data-people-search]").forEach(function (input) {
    var picker = element("div", "people-picker");
    var list = element("ul", "people-picker-list");
    list.id = input.id + "-people";
    list.hidden = true;
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Találatok");
    input.before(picker);
    picker.append(input, list);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", list.id);
    input.setAttribute("aria-expanded", "false");

    var timer;
    var controller;
    var active = -1;

    function options() {
      return list.querySelectorAll("[role=option]");
    }

    function highlight(index) {
      active = index;
      options().forEach(function (option, position) {
        option.setAttribute("aria-selected", String(position === index));
        if (position === index) {
          input.setAttribute("aria-activedescendant", option.id);
          option.scrollIntoView({ block: "nearest" });
        }
      });
      if (index < 0) input.removeAttribute("aria-activedescendant");
    }

    function toggle(open) {
      list.hidden = !open;
      input.setAttribute("aria-expanded", String(open));
      if (!open) highlight(-1);
    }

    function cancel() {
      clearTimeout(timer);
      if (controller) controller.abort();
    }

    function choose(option) {
      cancel();
      input.value = option.dataset.email;
      toggle(false);
    }

    function show(people) {
      list.replaceChildren.apply(
        list,
        people.length
          ? people.map(function (person, index) {
              return personOption(person, list.id + "-" + index);
            })
          : [element("li", "people-picker-empty", "Nincs találat.")]
      );
      highlight(-1);
      toggle(true);
    }

    input.addEventListener("input", function () {
      cancel();
      var query = input.value.trim();
      if (query.length < 2) {
        toggle(false);
        return;
      }
      timer = setTimeout(function () {
        controller = new AbortController();
        fetch(url + "?q=" + encodeURIComponent(query), {
          signal: controller.signal,
          headers: { Accept: "application/json" }
        })
          .then(function (response) {
            if (!response.ok) throw new Error(response.status);
            return response.json();
          })
          .then(function (data) {
            if (document.activeElement === input) show(data.people);
          })
          .catch(function (error) {
            if (error.name !== "AbortError") toggle(false);
          });
      }, 200);
    });

    input.addEventListener("keydown", function (event) {
      if (list.hidden) return;
      var count = options().length;
      if (event.key === "ArrowDown" && count) {
        event.preventDefault();
        highlight((active + 1) % count);
      } else if (event.key === "ArrowUp" && count) {
        event.preventDefault();
        highlight(active <= 0 ? count - 1 : active - 1);
      } else if (event.key === "Enter" && active >= 0) {
        event.preventDefault();
        choose(options()[active]);
      } else if (event.key === "Escape") {
        event.preventDefault();
        toggle(false);
      }
    });

    // Keeps the focus in the field, so that blur only means leaving it.
    list.addEventListener("mousedown", function (event) { event.preventDefault(); });
    list.addEventListener("click", function (event) {
      var option = event.target.closest("[role=option]");
      if (option) choose(option);
    });
    input.addEventListener("blur", function () {
      cancel();
      toggle(false);
    });
  });
})();
