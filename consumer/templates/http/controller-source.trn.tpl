
class {{ data.name }} implements controller
    private source {{ data.source-type }}

    function construct; source {{ data.source-type }}
        this.source = move source

    consuming function routes routes; registered-routes routes
{% for group in data.paths %}        methods = instance route-methods; {{ group.path-source }}
{% for operation in group.operations %}        methods = methods.add; (instance http-method::{{ operation.method-key }};), this.adapt-handler{{ operation.index }}{% if operation.negotiated %}, true{% endif %}
{% endfor %}        registered-routes = registered-routes.register; move methods
{% endfor %}        return registered-routes
{% for group in data.paths %}{% for operation in group.operations %}
{{ operation.adapter }}{% endfor %}{% endfor %}