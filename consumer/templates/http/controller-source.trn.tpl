
class {{ data.name }} implements controller
    private source {{ data.source-type }}

    function construct; source {{ data.source-type }}
        this.source = move source

    consuming function routes routes; registered-routes routes
{% for operation in data.operations %}{% if operation.selected %}        registered-routes = registered-routes.endpoint; (instance http-method::{{ operation.method-key }};), {{ operation.path-source }}, this.adapt-handler{{ operation.index }}{% if operation.negotiated %}, true{% endif %}
{% endif %}{% endfor %}        return registered-routes
{% for operation in data.operations %}{% if operation.selected %}
{{ operation.adapter }}{% endif %}{% endfor %}